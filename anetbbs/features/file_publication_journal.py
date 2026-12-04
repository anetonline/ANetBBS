"""Private durable intent markers for file-library publication transactions.

Callers must hold the directory's exclusive publication lock throughout
begin, filesystem/database mutation and end. An unfinished marker is never
automatically cleared: after a process crash, readers/writers must fail
closed until an operator reconciles the private metadata with SQLite and
the public binary. This module does not recover or publish anything.

On Linux, both file contents and directory entries are fsynced. Windows
supports the process-crash marker through file fsync; its portable Python
API does not offer the POSIX directory-fsync power-loss guarantee.
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import stat


logger = logging.getLogger(__name__)
_MAX_MARKER_BYTES = 512 * 1024


def _locations(qdir, directory):
    supplied = os.fspath(qdir)
    if not os.path.isabs(supplied):
        raise OSError('Publication journal requires an absolute private directory')
    absolute = os.path.abspath(supplied)
    real = os.path.realpath(absolute)
    if os.path.normcase(real) != os.path.normcase(absolute):
        raise OSError('Publication journal directory must not contain symlinks')
    info = os.lstat(real)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError('Publication journal directory is not a directory')
    if os.name == 'posix' and (info.st_uid != os.geteuid() or
                               stat.S_IMODE(info.st_mode) != 0o700):
        raise OSError('Publication journal directory must be privately owned with mode0700')
    public = os.fspath(directory)
    if not os.path.isabs(public):
        raise OSError('Publication journal requires an absolute publication directory')
    public = os.path.normcase(os.path.realpath(public))
    identity = hashlib.sha256(public.encode('utf-8', errors='surrogatepass')).hexdigest()
    return Path(real), public, Path(real) / ('.publication-' + identity + '.json')


def _fsync_directory(directory):
    if os.name != 'posix':
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_exclusive(path, content):
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags, 0o600)
    # Eventlet wraps os.fdopen as a green pipe, which cannot open ordinary
    # disk descriptors on Windows. Builtin open preserves normal file I/O.
    with open(descriptor, 'wb', closefd=True) as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


def begin_journal(qdir, directory, metadata):
    """Exclusively create and flush a private intent marker; return its path.

    A partially created marker is deliberately retained after an I/O error.
    It must block access just like a complete marker until reviewed.
    """
    folder, public, marker = _locations(qdir, directory)
    if not isinstance(metadata, dict):
        raise TypeError('Publication journal metadata must be a JSON object')
    content = (json.dumps({'version': 1, 'directory': public, 'metadata': metadata},
                          ensure_ascii=True, allow_nan=False, sort_keys=True) + '\n').encode('ascii')
    if len(content) > _MAX_MARKER_BYTES:
        raise ValueError('Publication journal metadata is too large')
    _write_exclusive(marker, content)
    _fsync_directory(folder)
    return str(marker)


def unfinished_journal(qdir, directory):
    """Fail closed on any marker, including a corrupt file or a symlink."""
    _, _, marker = _locations(qdir, directory)
    return os.path.lexists(marker)


def _read_marker(marker, public):
    info = os.lstat(marker)
    if not stat.S_ISREG(info.st_mode):
        raise OSError('Publication journal marker is not a regular private file')
    if os.name == 'posix' and (info.st_uid != os.geteuid() or
                               stat.S_IMODE(info.st_mode) != 0o600):
        raise OSError('Publication journal marker permissions are unsafe')
    descriptor = os.open(marker, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with open(descriptor, 'rb', closefd=True) as source:
        content = source.read(_MAX_MARKER_BYTES + 1)
    try:
        payload = json.loads(content)
        valid = (len(content) <= _MAX_MARKER_BYTES and isinstance(payload, dict)
                 and payload.get('version') == 1 and payload.get('directory') == public
                 and isinstance(payload.get('metadata'), dict))
    except (ValueError, UnicodeError):
        valid = False
    if not valid:
        raise OSError('Publication journal marker is corrupt or belongs to another directory')
    return content


def end_journal(qdir, directory):
    """Remove a validated marker and flush its directory, or raise OSError.

    The caller must already know the database/filesystem outcome is safe.
    This function never treats corrupt or missing state as successful
    recovery and never requests a database rollback after a commit.
    """
    folder, public, marker = _locations(qdir, directory)
    content = _read_marker(marker, public)
    os.unlink(marker)
    try:
        _fsync_directory(folder)
    except OSError:
        # The caller still holds its lock. Restore the visible fail-closed
        # marker before release when removal could not be made durable.
        try:
            _write_exclusive(marker, content)
            _fsync_directory(folder)
        except OSError:
            logger.exception('Could not restore publication intent marker after directory fsync failure')
        raise
