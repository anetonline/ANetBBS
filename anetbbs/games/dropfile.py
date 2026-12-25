# anetbbs/games/dropfile.py
"""
Drop File Generator for ANetBBS Game Center

Generates the major drop file formats (DOOR.SYS, DORINFO1.DEF, DOOR32.SYS,
CHAIN.TXT, SFDOORS.DAT, BBSDEV.DRP) from a user session so that classic
BBS door games can be launched.
"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import __version__ as _ANETBBS_VERSION


def _u(user, field, default=None):
    """Read `field` from a user that may be a SQLAlchemy model OR a plain dict
    (telnet/SSH/rlogin sessions store user as a dict).

    Real field-injection gap found in a full access-control audit: these
    fixed-position, newline-delimited drop-file formats trust every field
    verbatim -- a username/email containing an embedded CR/LF injected
    extra physical lines, shifting every subsequent positional field
    (including DOOR.SYS's security-level line) out from under the door
    game reading it. Stripping CR/LF here, the one place every field in
    this module funnels through, closes it for all three formats.
    """
    if user is None:
        return default
    if isinstance(user, dict):
        val = user.get(field, default)
    else:
        val = getattr(user, field, default)
    if isinstance(val, str):
        val = val.replace('\r', '').replace('\n', '')
    return val


def _last_call(user, default='01/01/00'):
    """The caller's last call as MM/DD/YY, the date form every classic
    drop file uses. last_login may be a datetime or an ISO string (a
    terminal session keeps the user as a dict)."""
    val = _u(user, 'last_login')
    if isinstance(val, str):
        try:
            val = datetime.fromisoformat(val.replace('Z', '+00:00'))
        except ValueError:
            return default
    if not isinstance(val, datetime):
        return default
    return val.strftime('%m/%d/%y')


def _one_line(text, default=''):
    """A setting's text (BBS name, sysop name) as a single line."""
    text = str(text or '').replace('\r', ' ').replace('\n', ' ').strip()
    return text or default


INT16_MAX = 32767

# Access levels written to the classic formats. The environment
# (BBS_SECURITY) and the %S token use 255 for a sysop instead; each
# value is left as doors have been reading it.
SYSOP_LEVEL = 200
USER_LEVEL = 50


def _save(output_path, content, encoding='cp437'):
    """Write a drop file. The classic formats are CP437, what DOS-era
    doors and door kits read (an accented BBS name in UTF-8 came out as
    two wrong characters); a character CP437 lacks becomes "?".
    BBSDEV.DRP is UTF-8, as its spec says."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    # Readable by the BBS account only (0600), and never written through
    # a link someone left in its place.
    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    if hasattr(os, 'fchmod'):
        os.fchmod(fd, 0o600)        # an older file kept its old mode
    with open(fd, 'w', encoding=encoding, errors='replace', newline='') as f:
        f.write(content)

# Subscription expiration for formats that have one: ANetBBS accounts
# don't expire. See generate_door_sys_gap().
NO_EXPIRY_DATE = '12/31/37'


def _bbsdev_text(value, default):
    """A BBSDEV.DRP text field the spec (and OpenDoors' reader) accepts.

    The spec forbids control characters (below U+0020 and U+007F-U+009F)
    and Unicode whitespace at either end of a field. OpenDoors rejects
    the whole file otherwise ("Unable to read or validate BBSDEV.DRP"),
    so one trailing space in a username, BBS name or sysop name stopped
    every BBSDEV.DRP door. Lone surrogates, which can't be written as
    UTF-8, go too. An empty result becomes the default.
    """
    text = ''.join(ch for ch in str(value or '')
                   if ord(ch) >= 0x20 and not 0x7f <= ord(ch) <= 0x9f
                   and not 0xd800 <= ord(ch) <= 0xdfff)
    return text.strip() or default


def _seconds_since_midnight():
    now = datetime.now()
    return now.hour * 3600 + now.minute * 60 + now.second


def _screen(window_size, default=(80, 24)):
    """(cols, rows) from a window_size tuple, or the default if it is
    missing or not two positive numbers."""
    try:
        cols, rows = int(window_size[0]), int(window_size[1])
        if cols <= 0 or rows <= 0:
            raise ValueError
        return cols, rows
    except (TypeError, ValueError, IndexError):
        return default


def generate_door_sys(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                      output_path=None, tw2002_compat=False):
    """
    Generate a DOOR.SYS drop file (52-line format).

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in minutes
        bbs_name: Name of the BBS
        output_path: Full path to write the file (optional)

    Returns:
        String content of the drop file
    """
    now = datetime.now()  # local time — must match dosemu2's DOS clock
    last_login = _u(user, 'last_login')
    last_call = last_login.strftime('%m/%d/%Y') if last_login else '01/01/2000'
    seconds_remaining = minutes_remaining * 60

    # Split username into first/last for standard DOOR.SYS lines 7/8
    parts = (_u(user, 'username') or 'User').split(None, 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ''

    security_level = SYSOP_LEVEL if _u(user, 'is_admin') else USER_LEVEL
    # Pascal BYTE holds 0-255; many DOS doors store times-called in a BYTE.
    # login_count above 255 causes a range-check error (Turbo Pascal error 201)
    # in games that read DOOR.SYS line 14 into a BYTE variable.
    login_count = min(_u(user, 'login_count') or 1, 255)

    # NOTE: COM1: + 38400 (NOT COM0: + 0) — telling LORD/TradeWars/etc.
    # that the user is a remote BBS caller on a FOSSIL-driven COM1, NOT
    # a local-console user. With "COM0:" + "0", many doors (LORD especially)
    # silently switch to BIOS-only screen output even when their own config
    # is set to FOSSIL — and the BBS's TCP-nullmodem bridge then sees no
    # bytes. LORD's local-detection logic looks at lines 1+2 of DOOR.SYS
    # and short-circuits the FOSSIL path if either is "local".
    #
    # TW2002 DOOR.SYS layout (confirmed from TW2002 validation warnings):
    #   Line 7-9:  first name / last name / location
    #   Line 13:   caller security level
    #   Line 14:   times called
    #   Line 15:   sysop security level  (numeric — NOT last call date)
    #   Line 16:   seconds remaining
    #   Line 17:   time on today (numeric)
    #   Line 18:   time left today in minutes  (numeric "Time Left")
    #   Line 19:   GR/NG/7E  ← TW2002 reads ANSI type from HERE, not line 18
    #   Line 20:   expert mode
    #   Line 21:   page length  (numeric)
    lines = [
        'COM1:',          # Line 1:  COM port (COM1 = use FOSSIL on COM1)
        '38400',          # Line 2:  Baud rate (any non-zero = non-local)
        '8',              # Line 3:  Data bits
        str(node_number), # Line 4:  Node number
        '38400',          # Line 5:  DTE rate (match line 2)
        'Y',              # Line 6:  Screen clear (Y=on)
        first_name,       # Line 7:  First name
        last_name,        # Line 8:  Last name
        'Unknown',        # Line 9:  Location/city
        '000-000-0000',   # Line 10: Home phone
        '000-000-0000',   # Line 11: Business phone
        'PASSWORD',       # Line 12: Password placeholder
        str(security_level),     # Line 13: Caller security level
        str(login_count),        # Line 14: Times called
        # Line 15: Standard PCBoard format = last date on (MM/DD/YYYY).
        # TW2002 is the exception — it reads line 15 as sysop security level
        # (numeric). LORD and all other doors expect a date string; passing
        # a number causes date parsing to fail → array[0] → error 201.
        str(security_level) if tw2002_compat else last_call,  # Line 15
        str(seconds_remaining),  # Line 16: Seconds remaining today
        '0',                     # Line 17: Time on today
        str(seconds_remaining),  # Line 18: TW2002 reads this as SECONDS (not minutes)
        'GR',                    # Line 19: Graphics (GR=ANSI) ← TW2002 reads from HERE
        'N',                     # Line 20: Expert mode
        '25',                    # Line 21: Page length (TW2002 validates)
        '',                      # Line 22: Conference scanned
        '01/01/2099',            # Line 23: Expiration date
        str(_u(user, 'id') or 0), # Line 24: User file record position
        'ANSI',                  # Line 25: Default protocol (ANSI)
        '0',                     # Line 26: Total uploads
        '0',                     # Line 27: Total downloads
        '0',                     # Line 28: Daily download total (KB)
        '9999999',               # Line 29: Daily download limit (KB)
        now.strftime('%m/%d/%Y'),  # Line 30: Today's date
        now.strftime('%H:%M'),     # Line 31: Current time
        bbs_name,                  # Line 32: BBS name
        'Sysop',                   # Line 33: SysOp name
        str(node_number),          # Line 34: Node number (again)
        '38400',                   # Line 35: Max baud rate
        'Y',                       # Line 36: FOSSIL driver
        _u(user, 'username') or '',# Line 37: User's handle
        '0',                       # Line 38: Total uploads (KB)
        '0',                       # Line 39: Total downloads (KB)
        _u(user, 'email') or '',   # Line 40: User's email
        '0',                       # Line 41: Number of messages posted
        '0',                       # Line 42: Number of messages read
        '0',                       # Line 43: Page length in lines
        'Y',                       # Line 44: ANSI graphics
        'Y',                       # Line 45: Record locking
        '1',                       # Line 46: Default transfer protocol
        'N',                       # Line 47: Door registration flag
        str(security_level),       # Line 48: Network access level
        'N',                       # Line 49: Screen blanking
        '0',                       # Line 50: Number of calls today
        'N',                       # Line 51:
        '0',                       # Line 52:
    ]

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content)

    return content


def generate_door_sys_gap(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                          output_path=None, window_size=None):
    """
    Generate a DOOR.SYS drop file using the "GAP-style" field layout --
    a real, different, and incompatible DOOR.SYS dialect from the one
    generate_door_sys() above produces.

    Why a second DOOR.SYS generator exists at all: DOOR.SYS was never
    a single standardized format -- multiple real BBS door-kit
    conventions assign its ~52 lines to different fields in a
    different order. generate_door_sys() above was built and verified
    against TW2002's own validation warnings (confirmed live: LORD and
    TradeWars both work correctly against it) -- but a sysop's real
    report (a door reading DOOR.SYS immediately said "no time left" on
    launch) traced to that door expecting the OTHER real convention,
    which OpenDoors' own dropfile auto-detector calls "GAP" internally
    (third_party/OpenDoors/ODInEx1.c, DOORSYS_GAP branch -- fetched
    and hand-counted directly from the real upstream source at
    github.com/RealDeuce/OpenDoors, not guessed). Confirmed root
    cause: generate_door_sys()'s line 19 is the literal string 'GR'
    (a graphics-type marker in ITS convention) -- but GAP-style
    DOOR.SYS reads user_timelimit from line 19, and atoi("GR") is 0.
    Rather than rewrite the existing, working, TW2002-verified
    generator (breaking LORD/TradeWars to fix a different door), this
    is a second, independently-selectable generator implementing the
    real GAP-style field order instead, verified the same way:
    fields 1-31 are hand-counted directly against ODInEx1.c's own
    "/* Read line N. */" source comments, field by field. Fields
    32-52 involve OpenDoors internally reusing earlier read buffers in
    a way that doesn't cleanly map to "write field X to get value Y
    back" -- those are conservative blank placeholders (matching how
    every OTHER dropfile generator in this module already treats
    genuinely obscure trailing fields), not independently verified
    the same way 1-31 are.

    Lines 1-31 also follow Synchronet's own GAP DOOR.SYS writer
    (src/sbbs3/xtrn_sec.cpp, XTRN_GAP). Line 1 is not unused: OpenDoors
    only recognises the file as GAP style when line 1 reads "COMn:" and
    takes the port from it, and other door kits treat a blank line 1 as
    a local session (BBS Wordle's DOS build then never writes to COM1:
    the caller sees a black screen). A DOS door under DOSBox talks to
    COM1 through the FOSSIL driver, so line 1 is "COM1:", the same as
    generate_door_sys(). Line 18 is the time left in seconds; a door
    that reads it and finds it blank says the caller's time expired.

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in MINUTES (GAP-style
            reads this field directly with no seconds/minutes conversion,
            unlike CHAIN.TXT)
        bbs_name: Name of the BBS (unused by this format directly, kept
            for signature consistency with the other generators)
        output_path: Full path to write the file (optional)
        window_size: (cols, rows) of the caller's screen; line 21 is the
            rows. Falls back to 25, the DOS screen.

    Line 25 is the caller's subscription expiration date. ANetBBS has no
    expiring accounts, so it is a far-off 12/31/37: a door that reads
    two-digit years with the usual cutoff sees 2037, and 2037 still
    fits a door that turns the date into a 32-bit time. It used to be
    the last-call date, which a door that checks it could take as
    already expired.

    Returns:
        String content of the drop file
    """
    del bbs_name  # not part of GAP-style DOOR.SYS's own field set
    _cols, rows = _screen(window_size, default=(80, 25))
    # MM/DD/YY, as the GAP spec and Synchronet write it.
    last_call = _last_call(user)
    security_level = SYSOP_LEVEL if _u(user, 'is_admin') else USER_LEVEL
    login_count = min(_u(user, 'login_count') or 1, 255)

    lines = [
        'COM1:',                        # 1: COM port (COM1 = the FOSSIL/serial line)
        '38400',                        # 2: Connect speed
        '8',                            # 3: Data bits (Synchronet writes 8)
        str(node_number),               # 4: Node number
        '38400',                        # 5: DTE rate
        'Y',                            # 6: Screen display
        'Y',                            # 7: Printer toggle
        'Y',                            # 8: Page bell
        'N',                            # 9: Caller alarm
        _u(user, 'username') or 'User', # 10: User name
        'Unknown',                      # 11: User location
        '000-000-0000',                 # 12: Home phone
        '000-000-0000',                 # 13: Data phone
        '',                             # 14: Password (never echo a real one)
        str(security_level),            # 15: Security level
        str(login_count),               # 16: Times called
        last_call,                      # 17: Last date on (MM/DD/YY)
        str(minutes_remaining * 60),    # 18: Time remaining, in SECONDS
        str(minutes_remaining),         # 19: Time remaining, in MINUTES
        'GR',                           # 20: Graphics type (GR -> ANSI on, RIP off)
        str(rows),                      # 21: Screen length
        'N',                            # 22: Expert mode
        '',                             # 23: Registered conferences
        '0',                            # 24: Conference came from (no comma)
        NO_EXPIRY_DATE,                 # 25: Expiration date (MM/DD/YY), see above
        str(_u(user, 'id') or 0),       # 26: User record number
        'Z',                            # 27: Default protocol (Zmodem)
        '0',                            # 28: Total uploads
        '0',                            # 29: Total downloads
        '0',                            # 30: Daily download total (KB)
        '',                             # 31: unused
    ]
    # 32-52: conservative blank placeholders -- see docstring above.
    lines += [''] * 21

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content)

    return content


def generate_dorinfo(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                     output_path=None, sysop_name=None):
    """
    Generate a DORINFO1.DEF drop file.

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in minutes
        bbs_name: Name of the BBS
        output_path: Full path to write the file (optional)
        sysop_name: The configured sysop name, for lines 2 and 3;
            "Sysop User" when none is set.

    Line 6 is the network type, 0, as Synchronet writes it (it used to
    be the node number).

    Returns:
        String content of the drop file
    """
    parts = (_u(user, 'username') or 'User').split(None, 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ''

    sysop_parts = (_one_line(sysop_name) or 'Sysop User').split(None, 1)
    if len(sysop_parts) < 2:
        sysop_parts.append('')
    security_level = SYSOP_LEVEL if _u(user, 'is_admin') else USER_LEVEL

    # COM1 + 38400 baud — same FOSSIL/non-local rationale as DOOR.SYS above.
    lines = [
        _one_line(bbs_name, 'ANetBBS'),  # BBS name
        sysop_parts[0],     # Sysop first name
        sysop_parts[1],     # Sysop last name
        'COM1',             # COM port (COM0 = local; doors fall back to BIOS)
        '38400 BAUD,8,N,1', # Baud/data bits
        '0',                # Network type (0, as Synchronet writes it)
        first_name,         # User first name
        last_name,          # User last name
        'Unknown',          # Location
        '1',                # ANSI flag (1=ANSI, 0=ASCII)
        str(security_level),    # Security level
        str(minutes_remaining), # Minutes remaining
        '-1',               # Subscription days remaining (-1=unlimited)
    ]

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content)

    return content


def generate_door32(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                    output_path=None, comm_handle=None, local=False):
    """
    Generate a DOOR32.SYS drop file (modern 32-bit format).

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in minutes
        bbs_name: Name of the BBS
        output_path: Full path to write the file (optional)
        comm_handle: Override for the comm handle field.
            None / not supplied → type 1 / handle 0 (FOSSIL, for DOS doors).
            -1   → type 2 / handle -1 (Mystic Linux STDIO convention).
                   RMDoor/DDPlus and most modern FPC door kits treat
                   ComNum=-1 on UNIX as a signal to use Write(StdOut)/ReadKey
                   (PTY-safe) instead of fpSend/fpRecv, which fail with
                   ENOTSOCK on a PTY and produce an instant carrier-drop exit.
            >= 0 → type 2 / handle N (real inherited socket fd).
        local: write comm type 0 / handle -1, as Synchronet does for a
            door on stdio (the 'door32.sys.local' choice). OpenDoors 6.4
            and later reject handle -1 with type 2 or 1: their line 2
            parser (ODParseOpenHandle) accepts digits only and the door
            exits at start. With type 0 they skip the handle and run on
            the terminal (od_force_local), which on a PTY is the caller.
            Such a door believes it is local, so it may ignore time
            limits or offer sysop keys; BBSDEV.DRP has no such catch.
            comm_handle is ignored when this is set.

    Returns:
        String content of the drop file
    """
    parts = (_u(user, 'username') or 'User').split(None, 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ''
    full_name = f'{first_name} {last_name}'.strip()

    security_level = SYSOP_LEVEL if _u(user, 'is_admin') else USER_LEVEL

    # Comm type and handle selection:
    # DOS doors (door_dos) → type 1 / handle 0: FOSSIL on COM1 via TCP nullmodem.
    # Native Linux PTY doors (door_native) → type 2 / handle -1: Mystic STDIO
    # convention. fpSend/fpRecv fail with ENOTSOCK on a PTY fd, so we signal
    # the door kit to use stdin/stdout directly instead.
    if local:
        comm_type = 0
        comm_handle = -1
    elif comm_handle is None:
        comm_type = 1
        comm_handle = 0
    elif comm_handle == -1:
        comm_type = 2
    else:
        comm_type = 2

    lines = [
        str(comm_type),        # Comm type
        str(comm_handle),      # Comm or socket handle
        '38400',               # Baud rate
        bbs_name,          # BBS name
        str(_u(user, 'id') or 0), # User ID
        full_name,                 # User's real name
        _u(user, 'username') or '',# User's handle/alias
        str(security_level),    # Security level
        str(minutes_remaining), # Minutes remaining this session
        '1',               # ANSI emulation (1=yes)
        str(node_number),  # Node number
    ]

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content)

    return content


def generate_chain_txt(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                       output_path=None, window_size=None):
    """
    Generate a CHAIN.TXT drop file (WWIV-style, 30-line format).

    Field layout confirmed directly against OpenDoors' own parser
    (third_party/OpenDoors/ODInEx1.c, the `FOUND_CHAIN_TXT` branch of
    its dropfile auto-detector) rather than guessed from a spec —
    the same verify-against-the-real-consumer discipline used
    throughout this project for dropfile formats. Lines OpenDoors
    reads but doesn't interpret into any od_control field are left
    blank; every line OpenDoors DOES populate a real field from is
    filled with a real, working value. Note line 16 (time remaining)
    is read in SECONDS here, unlike DOOR.SYS/DOOR32.SYS's minutes —
    OpenDoors divides it by 60 immediately after reading.

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in minutes
        bbs_name: Name of the BBS, for line 22
        output_path: Full path to write the file (optional)
        window_size: (cols, rows) tuple for the real terminal size.
            Real live bug: lines 9/10 (screen width/length) used to be
            hardcoded '80'/'24' literals regardless of the session's
            actual size -- a sysop connected at 132x37 (confirmed
            working correctly for the built-in MRC client's own
            width/height detection) still had every door reading this
            format's dropfile see a flat 80x24. Falls back to (80, 24)
            when not supplied or malformed, matching every other
            dropfile generator's own safe-default convention.

    Returns:
        String content of the drop file
    """
    try:
        cols, rows = int(window_size[0]), int(window_size[1])
        if cols <= 0 or rows <= 0:
            raise ValueError
    except (TypeError, ValueError, IndexError):
        cols, rows = 80, 24
    parts = (_u(user, 'username') or 'User').split(None, 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ''

    security_level = SYSOP_LEVEL if _u(user, 'is_admin') else USER_LEVEL
    # OpenDoors reads line 16 into a 16-bit value before dividing by 60,
    # so more than 32767 seconds wraps (547 minutes came out as -545, and
    # an unlimited caller as 347). Synchronet caps it the same way.
    seconds_remaining = min(max(int(minutes_remaining * 60), 0), INT16_MAX)

    # Lines checked against Synchronet's CHAIN.TXT writer (xtrn_sec.cpp,
    # XTRN_WWIV) and OpenDoors' reader. Numeric fields are 0, not blank,
    # for a strict WWIV door.
    lines = [
        str(_u(user, 'id') or 0),      # 1: User number
        _u(user, 'username') or '',    # 2: User handle
        f'{first_name} {last_name}'.strip(),  # 3: User name
        '',                            # 4: Callsign (ham radio field, N/A)
        '0',                           # 5: Age (not kept)
        'U',                           # 6: Sex (unknown)
        '0',                           # 7: Gold / credits
        _last_call(user),              # 8: Last date on (MM/DD/YY)
        str(cols),                     # 9: Screen width
        str(rows),                     # 10: Screen length
        str(security_level),           # 11: Security level
        '1' if _u(user, 'is_admin') else '0',  # 12: Is sysop
        '0',                           # 13: Is co-sysop
        '1',                           # 14: ANSI (1=yes)
        '1',                           # 15: Non-zero if remote (always true here)
        str(seconds_remaining),        # 16: Time remaining, in SECONDS
        '',                            # 17: unused
        '',                            # 18: unused
        '',                            # 19: unused
        '38400',                       # 20: Baud rate
        '1',                           # 21: COM port (OpenDoors: port = this - 1)
        _one_line(bbs_name, 'ANetBBS'),  # 22: System name
        # 23: Synchronet writes the sysop name; OpenDoors keeps it as the
        # caller's password. Blank: never a real password, nor a name a
        # door might take for one.
        '',
        '0',                           # 24: Logon time (seconds after midnight)
        '0',                           # 25: Time on this call (seconds)
        '0',                           # 26: Uploaded KB
        '0',                           # 27: Uploaded files
        '0',                           # 28: Downloaded KB
        '0',                           # 29: Downloaded files
        '8N1',                         # 30: Data, parity, stop bits (8-bit for OpenDoors)
    ]

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content)

    return content


def generate_sfdoors_dat(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                         output_path=None):
    """
    Generate an SFDOORS.DAT drop file (Spitfire-style format).

    Field layout confirmed directly against OpenDoors' own parser
    (third_party/OpenDoors/ODInEx1.c's `ODInitReadSFDoorsDAT()`), which
    documents every line with its own inline comment -- the clearest
    of the four formats this module supports to verify, since there
    was no need to infer meaning from surrounding logic the way
    CHAIN.TXT required. Only lines 1-33 are actually required by the
    parser (it returns failure if any of those are missing); lines
    34+ are read best-effort, so this generator stops at 35 rather
    than also emitting the DOS-serial-hardware-specific IRQ/port-
    address lines that follow, which have no meaning for a modern
    telnet/SSH/PTY-based install.

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in minutes
        bbs_name: Name of the BBS (unused by this format directly,
            kept for signature consistency with the other generators)
        output_path: Full path to write the file (optional)

    Returns:
        String content of the drop file
    """
    del bbs_name  # not part of SFDOORS.DAT's own field set
    security_level = SYSOP_LEVEL if _u(user, 'is_admin') else USER_LEVEL

    lines = [
        str(_u(user, 'id') or 0),      # 1: User number
        _u(user, 'username') or 'User',  # 2: User name
        '',                            # 3: Password (left blank)
        (_u(user, 'username') or 'User').split(None, 1)[0],  # 4: First name
        '38400',                       # 5: Baud rate
        '1',                           # 6: COM port (it was the node number)
        str(min(max(int(minutes_remaining), 0), INT16_MAX)),  # 7: Time left, MINUTES
        str(_seconds_since_midnight()),  # 8: Seconds since midnight (now)
        '',                            # 9: unused
        'T',                           # 10: ANSI mode (T=true)
        str(security_level),           # 11: Security level
        '0',                           # 12: Upload count
        '0',                           # 13: Download count
        '',                            # 14: unused
        '0',                           # 15: Login time (minutes since midnight)
        '',                            # 16: unused
        # 17: "Sysop next": the sysop wants to chat after this caller.
        # Not "this caller is the sysop"; Synchronet always writes FALSE.
        'F',
        '',                            # 18: unused
        '',                            # 19: unused
        '',                            # 20: unused
        'T',                           # 21: Error-free connection (telnet/SSH always is)
        '0',                           # 22: Current message area
        '0',                           # 23: Current file area
        str(node_number),              # 24: Current node number
        '',                            # 25: unused
        '',                            # 26: unused
        '',                            # 27: unused
        '0',                           # 28: Kilobytes downloaded today
        '0',                           # 29: Kilobytes uploaded, total
        '0',                           # 30: Kilobytes downloaded, total
        '000-000-0000',                # 31: Home phone
        'Unknown',                     # 32: Home location
        '',                            # 33: unused (last REQUIRED line)
        'F',                           # 34: RIP mode (optional)
        'F',                           # 35: Wants chat (optional)
    ]

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content)

    return content


def generate_bbsdev_drp(user, node_number, minutes_remaining=60, bbs_name='ANetBBS',
                        output_path=None, sysop_name=None, window_size=None,
                        comm_handle=None):
    """
    Generate a BBSDEV.DRP drop file (RealDeuce's bbsdev.drp spec,
    https://github.com/RealDeuce/bbsdev.drp) -- a newer, UTF-8/CRLF-
    strict, 19-line format. Field layout confirmed directly against the
    spec's own ABNF grammar and reference examples, same
    verify-against-the-real-consumer discipline used throughout this
    module for the other formats (and against the reader added to
    OpenDoors itself for RDQ3/ANetCHESS, third_party/OpenDoors's own
    ODInEx1.c FOUND_BBSDEV_DRP branch).

    Only the "stdio" communications type is emitted here -- ANetBBS
    launches every door_native game (RDQ3, ANetCHESS) over a PTY with
    fd 0/1/2 as the real channel, and BBSDEV.DRP's "stdio" type is a
    clean, dedicated way to say that. This sidesteps the fragile
    Comm-Type=2/Handle=-1 "use stdio" SENTINEL DOOR32.SYS callers have
    to use instead (see generate_door32()'s own comm_handle docstring,
    and door32.c's WriteFixedDoor32Sys() on the RDQ3/ANetCHESS side,
    which exists ONLY to work around that sentinel not being understood
    generically) -- BBSDEV.DRP has no equivalent hack to work around.
    door_dos/door_dosemu games are DOS binaries under FOSSIL emulation,
    a communications type this generator (and the OpenDoors reader
    it's paired with) doesn't support, so they keep using DOOR32.SYS/
    DOOR.SYS instead; write_drop_file() only calls this generator for
    games a sysop has explicitly configured with drop_file_type
    'bbsdev.drp'.

    Per spec, a producer MUST also announce the file via the
    BBSDEV_DRP environment variable in the door's own environment --
    that's the door_runner.py fork's job (see its BBSDEV_DRP env var
    assignment, set from this function's return value), not this
    generator's.

    Args:
        user: User model instance
        node_number: Integer node number
        minutes_remaining: Session time remaining in minutes; converted
            to line 11's real RFC 3339 UTC deadline timestamp (now +
            this many minutes). Values at or above
            core.time_budget.UNLIMITED_MINUTES leave line 11 blank
            ("no forced deadline") instead of writing a deadline.
        bbs_name: Name of the BBS (used for both line 14's software
            name and line 15's board name -- ANetBBS doesn't track
            those as two separate concepts the way the spec allows)
        output_path: Full path to write the file (optional)
        sysop_name: Sysop's alias for line 16. Defaults to 'Sysop',
            matching generate_dorinfo()'s own hardcoded fallback, when
            the caller (write_drop_file(), via door_runner.py) doesn't
            have a real configured value to pass.
        window_size: (cols, rows) tuple for the real terminal size --
            see generate_chain_txt()'s own docstring for the real live
            bug this fixes (screen width/height lines hardcoded to
            80x24 regardless of the session's actual size). Falls back
            to (80, 24) when not supplied or malformed.
        comm_handle: Windows only: the inherited socket handle the door
            talks to the caller on. Written as the spec's "socket"
            communications type with the handle as its parameter
            (Windows has no PTY to hand over as stdio). None means stdio.

    Returns:
        String content of the drop file
    """
    try:
        cols, rows = int(window_size[0]), int(window_size[1])
        if cols <= 0 or rows <= 0:
            raise ValueError
    except (TypeError, ValueError, IndexError):
        cols, rows = 80, 24
    user_id = _u(user, 'id') or 0
    # Line 4 is cleaned for the spec; line 5, the stable key doors file
    # saved games under, is the plain user id and never changes.
    username = _bbsdev_text(_u(user, 'username'), 'User')
    security_level = USER_LEVEL  # admins get the 'sysop' role on line 17

    # Line 11 (time of logoff) is a real deadline TIMESTAMP per spec
    # (RFC 3339 UTC), not a relative minute/second count like every
    # other format here -- confirmed against the real OpenDoors reader
    # (ODInitReadBBSDevDropFile() in ODInEx1.c). Previously this
    # accepted minutes_remaining as a parameter but never actually
    # used it anywhere, always leaving line 11 blank ("no forced
    # deadline") regardless of the caller's real value -- not broken
    # (an empty deadline is a valid, spec-legal "no limit"), but it
    # meant this format never benefited from the real per-user time
    # budget the other formats now report (see core/time_budget.py).
    # UNLIMITED_MINUTES is the shared "don't enforce anything" sentinel
    # every other caller already uses for that same case -- treated
    # the same way here, by genuinely leaving no deadline rather than
    # writing some enormous, meaningless future timestamp.
    from ..core.time_budget import UNLIMITED_MINUTES
    if minutes_remaining is not None and minutes_remaining < UNLIMITED_MINUTES:
        deadline = (datetime.now(timezone.utc) + timedelta(minutes=minutes_remaining))
        deadline_str = deadline.strftime('%Y-%m-%dT%H:%M:%SZ')
    else:
        deadline_str = ''

    lines = [
        '1.0',                          # 1: Format version
        'stdio' if comm_handle is None else 'socket',   # 2: Communications type
        '' if comm_handle is None else str(int(comm_handle)),  # 3: parameters (socket handle)
        username,                       # 4: User alias
        str(user_id),                   # 5: Unique user key (opaque; the DB user id)
        str(cols),                      # 6: Screen width
        str(rows),                      # 7: Screen height
        'Y',                            # 8: ANSI
        'N',                            # 9: RIP
        '',                             # 10: CTerm version (not detected)
        deadline_str,                   # 11: Time of logoff (RFC 3339 UTC deadline)
        'IBM437',                       # 12: Encoding
        'en-US',                        # 13: Language
        _bbsdev_text(f'ANetBBS {_ANETBBS_VERSION}', 'ANetBBS'),  # 14: BBS software name and version
        _bbsdev_text(bbs_name, 'ANetBBS'),  # 15: Board name
        _bbsdev_text(sysop_name, 'Sysop'),  # 16: Sysop alias
        # 17: Access level -- the "sysop" token is more portable/
        # expressive than a magic security number, and BBSDEV.DRP is
        # the one format here that actually defines it; every other
        # generator in this module has no equivalent to reach for.
        'sysop' if _u(user, 'is_admin') else str(security_level),
        str(node_number),               # 18: Node number
        'N',                            # 19: Show local display
    ]

    content = '\r\n'.join(lines) + '\r\n'

    if output_path:
        _save(output_path, content, 'utf-8')  # the spec's encoding

    return content


KNOWN_DROP_TYPES = ('door.sys', 'door.sys.gap', 'dorinfo', 'door32.sys',
                    'door32.sys.local', 'chain.txt', 'sfdoors.dat',
                    'bbsdev.drp')


def write_drop_file(user, game, node_number, minutes_remaining=60,
                    bbs_name='ANetBBS', token_ctx=None, sysop_name=None,
                    window_size=None, comm_handle=None):
    """
    Write the appropriate drop file for a game.

    Args:
        user: User model instance
        game: Game model instance
        node_number: Allocated node number
        minutes_remaining: Session time remaining
        bbs_name: BBS name string
        token_ctx: Optional Synchronet/Mystic %-token context. When supplied,
                   `Game.drop_file_path` is %-expanded — so a sysop can write
                   `%Pdoor32.sys` instead of `data/temp/node{node}/door32.sys`.
        sysop_name: Sysop name, for the formats with a field for it
                   (dorinfo, bbsdev.drp).
        window_size: (cols, rows) tuple for the real terminal size,
                   used only by the two formats with a dedicated
                   screen-width/height field (chain.txt, bbsdev.drp --
                   see generate_chain_txt()'s docstring for the real
                   live bug this fixes). Falls back to (80, 24) when
                   not supplied.
        comm_handle: Windows only: the socket handle a DOOR32 door
                   talks over (see win_door.py). When given, DOOR32.SYS
                   says comm type 2 with this handle, as Synchronet
                   writes it, instead of the Linux stdio convention.

    Returns:
        Path to the written drop file, or None if drop_file_type is 'none'
    """
    import os
    drop_type = (game.drop_file_type or 'none').lower()
    if drop_type == 'none' or not game.drop_file_path:
        return None

    output_path = game.drop_file_path

    # Apply the BBS token vocabulary if we have a context. This is the
    # primary supported substitution form; `{node}` below is legacy.
    if token_ctx is not None:
        from .node_paths import expand_tokens
        output_path = expand_tokens(output_path, token_ctx)

    # Legacy {node} placeholder support — kept for installs configured
    # before %-tokens existed. New games should use %P (Mystic) or %f
    # (Synchronet) instead.
    output_path = output_path.replace('{node}', str(node_number))

    # Resolve relative paths to absolute against the install dir.
    if not os.path.isabs(output_path):
        # Fall back to deriving the install dir from this file's own
        # location if BASE_DIR isn't accessible (which only happens in
        # unit tests with no app context) -- works on any install,
        # regardless of where the sysop put it.
        try:
            from ..config import get_config
            base = str(getattr(get_config(), 'BASE_DIR', None) or
                       Path(__file__).resolve().parents[2])
        except Exception:
            base = str(Path(__file__).resolve().parents[2])
        output_path = os.path.normpath(os.path.join(base, output_path))

    # If they gave us a DIRECTORY (common — "put the drop file inside this
    # folder"), append the standard filename for the type.
    if output_path.endswith(('/', os.sep)) or os.path.isdir(output_path):
        filename_for_type = {
            'door.sys': 'DOOR.SYS',
            'door.sys.gap': 'DOOR.SYS',
            'dorinfo': 'DORINFO1.DEF',
            'door32.sys': 'DOOR32.SYS',
            'door32.sys.local': 'DOOR32.SYS',
            'chain.txt': 'CHAIN.TXT',
            'sfdoors.dat': 'SFDOORS.DAT',
            'bbsdev.drp': 'BBSDEV.DRP',
        }.get(drop_type, 'DOOR.SYS')
        output_path = os.path.join(output_path.rstrip('/'), filename_for_type)

    # Make sure parent dir exists
    parent = os.path.dirname(output_path)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            pass

    if drop_type == 'door.sys':
        generate_door_sys(user, node_number, minutes_remaining, bbs_name, output_path)
    elif drop_type == 'door.sys.gap':
        generate_door_sys_gap(user, node_number, minutes_remaining, bbs_name, output_path,
                              window_size=window_size)
    elif drop_type == 'dorinfo':
        generate_dorinfo(user, node_number, minutes_remaining, bbs_name, output_path,
                         sysop_name=sysop_name)
    elif drop_type == 'door32.sys':
        # Native Linux PTY doors need comm_handle=-1 (Mystic STDIO convention)
        # so the door kit uses stdin/stdout instead of fpSend/fpRecv on a PTY fd.
        # Real bug found live (2026-09-29, "door32.sys doesn't work for
        # some"): this only special-cased 'door_native', but door_mystic,
        # door_mystic_mps, and door_synchronet are launched through the
        # exact same PTY-forking mechanism in door_runner.py (there is no
        # real socket handle to hand any of them either) -- they were
        # silently falling through to the DOS/FOSSIL default instead,
        # telling those doors to look for a COM1/FOSSIL interface that
        # doesn't exist in this architecture.
        game_type = getattr(game, 'game_type', '') or ''
        ch = (-1 if game_type in ('door_native', 'door_mystic',
                                   'door_mystic_mps', 'door_synchronet')
              else None)
        if comm_handle is not None:
            ch = comm_handle
        generate_door32(user, node_number, minutes_remaining, bbs_name, output_path,
                        comm_handle=ch)
    elif drop_type == 'door32.sys.local':
        # Comm type 0 / handle -1 for a door on the terminal, for OpenDoors
        # 6.4+ (see generate_door32's local argument).
        generate_door32(user, node_number, minutes_remaining, bbs_name, output_path,
                        local=True)
    elif drop_type == 'chain.txt':
        generate_chain_txt(user, node_number, minutes_remaining, bbs_name, output_path,
                           window_size=window_size)
    elif drop_type == 'sfdoors.dat':
        generate_sfdoors_dat(user, node_number, minutes_remaining, bbs_name, output_path)
    elif drop_type == 'bbsdev.drp':
        generate_bbsdev_drp(user, node_number, minutes_remaining, bbs_name, output_path,
                            sysop_name=sysop_name, window_size=window_size,
                            comm_handle=comm_handle)

    return output_path
