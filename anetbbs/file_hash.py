"""SHA-256 of files the BBS publishes, remembered in memory.

Used by the downloads page and the release feed, which anyone may ask.
A request must never write to disk, and asking again must not read a
large file again: results are kept per file until the file changes."""
import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict

logger = logging.getLogger(__name__)

_CHUNK = 1024 * 1024
_CACHE_MAX = 512
_SIDECAR_MAX_BYTES = 4096
_DIGEST_RE = re.compile(r'(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])')

_cache: OrderedDict = OrderedDict()     # path -> (identity, digest)
_cache_lock = threading.Lock()
_hash_lock = threading.Lock()           # one file is read at a time


def _identity(st):
    """Changes whenever the file's content may have."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _cached(path, identity):
    with _cache_lock:
        hit = _cache.get(path)
        if hit is None or hit[0] != identity:
            return None
        _cache.move_to_end(path)
        return hit[1]


def sha256_of_file(path):
    """Hex SHA-256 of the file, or None if it can't be read or keeps
    changing while it is read (an upload still in progress)."""
    path = os.path.realpath(path)
    try:
        digest = _cached(path, _identity(os.stat(path)))
        if digest:
            return digest
        with _hash_lock:                # whoever waited here finds it cached
            with open(path, 'rb') as fh:
                identity = _identity(os.fstat(fh.fileno()))
                digest = _cached(path, identity)
                if digest:
                    return digest
                h = hashlib.sha256()
                while chunk := fh.read(_CHUNK):
                    h.update(chunk)
                    time.sleep(0)       # let other web requests run
                if _identity(os.fstat(fh.fileno())) != identity:
                    logger.info('%s changed while its SHA-256 was computed',
                                os.path.basename(path))
                    return None
            digest = h.hexdigest()
            with _cache_lock:
                _cache[path] = (identity, digest)
                _cache.move_to_end(path)
                while len(_cache) > _CACHE_MAX:
                    _cache.popitem(last=False)
            return digest
    except OSError as exc:
        logger.warning('SHA-256 of %s: %s', os.path.basename(path), exc)
        return None


def published_sha256(path):
    """The checksum the sysop published beside the file (<file>.sha256),
    else the file's own. None if neither can be had."""
    sidecar = path + '.sha256'
    try:
        # The checksum file must be a real file in the same folder, not a
        # link to something elsewhere on the machine.
        if (os.path.isfile(sidecar)
                and os.path.dirname(os.path.realpath(sidecar))
                == os.path.dirname(os.path.realpath(path))):
            with open(sidecar, 'rb') as fh:
                text = fh.read(_SIDECAR_MAX_BYTES).decode('ascii', 'replace')
            match = _DIGEST_RE.search(text)
            if match:
                return match.group(0).lower()
    except OSError:
        pass
    return sha256_of_file(path)
