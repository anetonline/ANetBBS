"""
Extract a human-readable description from an uploaded archive.

Pulls FILE_ID.DIZ if present (the BBS-standard short description, max
~10 lines × 45 chars), then falls back to README.* / DESCRIPT.ION /
.txt files in the root of the archive.

Supports zip, tar (gzipped, bzipped, xz), 7z, rar, lha/lzh — but only
when the corresponding library or external tool is available. Returns
an empty string if nothing useful was found, never raises.
"""
import logging
import os
import tarfile
import zipfile
from collections import namedtuple

logger = logging.getLogger(__name__)

# Mirrors virus_scan.py's ScanResult shape.
ArchiveTestResult = namedtuple('ArchiveTestResult', ['ok', 'message'])

# Filenames searched in priority order. Case-insensitive.
DESCRIPTION_CANDIDATES = (
    'FILE_ID.DIZ',
    'file_id.diz',
    'FILEID.DIZ',
    'README.MD',
    'README.md',
    'README.TXT',
    'README.txt',
    'README',
    'readme.txt',
    'readme.md',
    'readme',
    'DESCRIPT.ION',
    'descript.ion',
    'INFO.TXT',
    'info.txt',
)

# Cap the extracted text — descriptions over a few KB aren't really
# descriptions, they're docs. The BBS file gallery wants a short blurb.
MAX_DESCRIPTION_BYTES = 4096

# Real vulnerability found in a security/performance audit:
# test_archive_integrity() below used to hand every member straight to
# zf.testzip()/a full read-through loop with no size check at all --
# exactly the operation a decompression bomb (a small compressed file
# whose header declares/produces a wildly disproportionate amount of
# decompressed output, e.g. classic 42.zip-style payloads) is built to
# abuse. This runs on every uploaded file (web/files.py, web/
# file_areas.py) before an upload is accepted, so any user with upload
# access could hang/exhaust a request thread for minutes deflating a
# bomb well within the existing 100MB UPLOAD_MAX_SIZE. A zip's central
# directory declares each member's uncompressed size without needing to
# decompress anything to read it, and a tar member's header size is what
# actually bounds how many bytes extractfile().read() can ever produce
# for that member -- so both are checked against this cap BEFORE paying
# for (or, for zip, at all avoiding) the decompression.
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1GiB


def extract_archive_description(path, *, raise_errors=False):
    """Return a description string pulled from the archive at *path*.

    Returns '' if the file isn't a recognized archive, or if no
    description-style file is present, or on any extraction error.
    Native background workers can request raise_errors=True to report
    exceptions on their owning thread instead of acquiring green log locks.
    """
    if not os.path.isfile(path):
        return ''
    name_lower = path.lower()
    try:
        if zipfile.is_zipfile(path):
            return _extract_from_zip(path)
        if tarfile.is_tarfile(path) or name_lower.endswith(
                ('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2',
                 '.tar.xz', '.txz')):
            return _extract_from_tar(path)
        if name_lower.endswith('.7z'):
            return _extract_from_7z(path, quiet=raise_errors)
        if name_lower.endswith('.rar'):
            return _extract_from_rar(path, quiet=raise_errors)
        if name_lower.endswith(('.lzh', '.lha')):
            return _extract_from_lha(path)
    except Exception:
        if raise_errors:
            raise
        logger.exception('archive description extraction failed for %s', path)
    return ''


def test_archive_integrity(path):
    """Test whether the archive at *path* is internally consistent.

    Returns an ArchiveTestResult. `ok=True` covers three distinct cases a
    caller should treat the same way (let the upload through): the
    archive tested clean, the format has no test API to run at all (lha),
    or the format's optional library isn't installed (7z/rar) -- fail
    open on anything we can't actually check, same philosophy as
    virus_scan.py ("better to allow than to silently swallow uploads on
    a misconfig"). Only a *confirmed* bad archive gets `ok=False`.
    """
    if not os.path.isfile(path):
        return ArchiveTestResult(True, 'file not found')
    name_lower = path.lower()
    try:
        if zipfile.is_zipfile(path):
            return _test_zip(path)
        if tarfile.is_tarfile(path) or name_lower.endswith(
                ('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2',
                 '.tar.xz', '.txz')):
            return _test_tar(path)
        if name_lower.endswith('.7z'):
            return _test_7z(path)
        if name_lower.endswith('.rar'):
            return _test_rar(path)
        if name_lower.endswith(('.lzh', '.lha')):
            return ArchiveTestResult(True, 'not tested (lha has no test API)')
    except Exception as exc:
        logger.exception('archive integrity test crashed for %s', path)
        return ArchiveTestResult(True, f'test crashed, allowing through: {exc}')
    return ArchiveTestResult(True, 'not a recognized archive format')


def _test_zip(path):
    with zipfile.ZipFile(path, 'r') as zf:
        # Declared uncompressed size, straight from the central
        # directory -- free to read, no decompression required. Check
        # it BEFORE testzip() below ever touches the compressed data.
        total = sum(info.file_size for info in zf.infolist())
        if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            return ArchiveTestResult(
                False,
                f'archive declares {total:,} bytes uncompressed (over the '
                f'{MAX_ARCHIVE_UNCOMPRESSED_BYTES:,}-byte test limit) -- '
                f'refusing to test, possible decompression bomb')
        bad = zf.testzip()
    if bad is not None:
        return ArchiveTestResult(False, f'corrupt member: {bad}')
    return ArchiveTestResult(True, 'clean')


def _test_tar(path):
    """tar has no CRC/testzip()-equivalent -- best-effort by reading
    every regular-file member through to completion.

    Each member's declared header size is what actually bounds how many
    bytes extractfile().read() can produce for it (tar has no separate
    "claims one size, contains another" trick the way a hand-crafted zip
    central directory could) -- so a running total against that same
    declared size, checked before each member's read-through, is a
    complete bound on the decompression-bomb risk in the loop below.
    """
    total = 0
    with tarfile.open(path, 'r:*') as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            total += member.size
            if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                return ArchiveTestResult(
                    False,
                    f'archive declares over {MAX_ARCHIVE_UNCOMPRESSED_BYTES:,} '
                    f'bytes uncompressed -- refusing to test, possible '
                    f'decompression bomb')
            fh = tf.extractfile(member)
            if fh is None:
                continue
            try:
                while fh.read(65536):
                    pass
            except (tarfile.TarError, OSError) as exc:
                return ArchiveTestResult(False, f'corrupt member {member.name}: {exc}')
    return ArchiveTestResult(True, 'clean (best-effort read-through, tar has no CRC test)')


def _test_7z(path):
    try:
        import py7zr
    except ImportError:
        return ArchiveTestResult(True, 'not tested (py7zr not installed)')
    try:
        with py7zr.SevenZipFile(path, 'r') as zf:
            zf.test()
    except Exception as exc:
        return ArchiveTestResult(False, f'corrupt: {exc}')
    return ArchiveTestResult(True, 'clean')


def _test_rar(path):
    try:
        import rarfile
    except ImportError:
        return ArchiveTestResult(True, 'not tested (rarfile not installed)')
    with rarfile.RarFile(path) as rf:
        bad = rf.testrar()
    if bad is not None:
        return ArchiveTestResult(False, f'corrupt member: {bad}')
    return ArchiveTestResult(True, 'clean')


# ---------------------------------------------------------------------------
# Format-specific extractors
# ---------------------------------------------------------------------------

def _extract_from_zip(path):
    with zipfile.ZipFile(path, 'r') as zf:
        names = zf.namelist()
        match = _find_match(names)
        if not match:
            return ''
        with zf.open(match) as fh:
            data = fh.read(MAX_DESCRIPTION_BYTES + 1)
    return _decode(data, match)


def _extract_from_tar(path):
    with tarfile.open(path, 'r:*') as tf:
        names = tf.getnames()
        match = _find_match(names)
        if not match:
            return ''
        member = tf.getmember(match)
        if not member.isfile():
            return ''
        fh = tf.extractfile(member)
        if fh is None:
            return ''
        data = fh.read(MAX_DESCRIPTION_BYTES + 1)
    return _decode(data, match)


def _extract_from_7z(path, quiet=False):
    try:
        import py7zr
    except ImportError:
        if not quiet:
            logger.debug('py7zr not installed; skipping 7z description extract')
        return ''
    with py7zr.SevenZipFile(path, 'r') as zf:
        names = zf.getnames()
        match = _find_match(names)
        if not match:
            return ''
        extracted = zf.read(targets=[match])
        bio = extracted.get(match)
        if bio is None:
            return ''
        data = bio.read(MAX_DESCRIPTION_BYTES + 1)
    return _decode(data, match)


def _extract_from_rar(path, quiet=False):
    try:
        import rarfile
    except ImportError:
        if not quiet:
            logger.debug('rarfile not installed; skipping rar description extract')
        return ''
    with rarfile.RarFile(path) as rf:
        names = rf.namelist()
        match = _find_match(names)
        if not match:
            return ''
        with rf.open(match) as fh:
            data = fh.read(MAX_DESCRIPTION_BYTES + 1)
    return _decode(data, match)


def _extract_from_lha(path):
    """LHA (.lzh) needs the external 'lha' tool — call it via subprocess
    rather than pulling in a hard dependency."""
    import shutil
    import subprocess
    if not shutil.which('lha'):
        return ''
    try:
        listing = subprocess.run(['lha', 'lq', path],
                                  capture_output=True, text=True, timeout=5)
        names = [l.strip().split()[-1] for l in listing.stdout.splitlines() if l.strip()]
        match = _find_match(names)
        if not match:
            return ''
        result = subprocess.run(['lha', 'pq', path, match],
                                  capture_output=True, timeout=5)
        return _decode(result.stdout[:MAX_DESCRIPTION_BYTES + 1], match)
    except Exception:
        return ''


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _find_match(names):
    """Find the highest-priority candidate file among *names*.

    *names* is the list of filenames inside the archive (may include
    directory paths). We match the basename, case-insensitive, and prefer
    files at the archive root over deeply nested ones.
    """
    by_priority = {n.lower(): i for i, n in enumerate(DESCRIPTION_CANDIDATES)}

    best = None
    best_pri = len(DESCRIPTION_CANDIDATES) + 1
    best_depth = 999

    for n in names:
        base = os.path.basename(n).lower()
        if base not in by_priority:
            continue
        pri = by_priority[base]
        depth = n.count('/') + n.count('\\')
        # Prefer lower priority number first, then shallower depth
        if (pri < best_pri) or (pri == best_pri and depth < best_depth):
            best = n
            best_pri = pri
            best_depth = depth
    return best


def _decode(data, source_name):
    """Decode archive contents (CP437 by default — BBS files predate UTF-8;
    fall back to UTF-8/latin-1 if it's clearly not CP437). Trim and cap."""
    if not data:
        return ''
    # Newer files (README.md from a github archive) are usually utf-8
    if source_name.lower().endswith('.md'):
        try:
            text = data.decode('utf-8', errors='replace')
        except Exception:
            text = data.decode('cp437', errors='replace')
    else:
        try:
            text = data.decode('cp437', errors='replace')
        except Exception:
            text = data.decode('latin-1', errors='replace')

    # Synchronet Ctrl-A colour codes would show as stray glyphs.
    from ..core.text_safety import strip_ctrla
    text = strip_ctrla(text)
    # Strip trailing nulls / whitespace
    text = text.rstrip('\x00 \r\n\t')
    if len(text) > MAX_DESCRIPTION_BYTES:
        text = text[:MAX_DESCRIPTION_BYTES].rstrip()
    return text
