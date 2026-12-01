"""Local, persistent listings with bounded background NAS scans.

Only the scanner callback touches the file area's storage. Readers use
atomic JSON snapshots under DATA_DIR, including while a NAS is offline.
"""
import datetime
import fcntl
import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)


class FileListingCache:
    def __init__(self, root, ttl=60):
        self.root = root
        self.ttl = ttl
        self.pool = ThreadPoolExecutor(max_workers=2,
                                       thread_name_prefix='file-listing')
        self.lock = threading.Lock()
        self.jobs = set()
        # Configure on the caller's thread. Importing eventlet for the first
        # time inside a native worker can disturb its threading bookkeeping.
        patcher = sys.modules.get('eventlet.patcher')
        self.native_offload = None
        if patcher is not None and patcher.is_monkey_patched('thread'):
            from eventlet import tpool
            self.native_offload = tpool.execute

    def _path(self, key):
        digest = hashlib.sha256(key.encode()).hexdigest()
        return os.path.join(self.root, digest)

    @staticmethod
    def _read(path):
        try:
            with open(path, encoding='utf-8') as fh:
                value = json.load(fh)
                return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    @classmethod
    def _snapshot(cls, path):
        data = cls._read(path)
        try:
            if not isinstance(data.get('checked_at', 0), (int, float)):
                return {}
            for row in data.get('files', []):
                if (not isinstance(row['name'], str)
                        or not isinstance(row['size'], int)
                        or not isinstance(row['description'], str)
                        or not isinstance(row['is_image'], bool)):
                    return {}
                datetime.datetime.fromisoformat(row['mtime'])
        except (KeyError, TypeError, ValueError):
            return {}
        return data

    @staticmethod
    def _write(path, value):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(value, fh)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def invalidate(self, key, rescan=False):
        os.makedirs(self.root, exist_ok=True)
        self._write(self._path(key) + '.generation',
                    {'token': str(uuid.uuid4()), 'rescan': rescan})

    def get(self, key, scan):
        """Return (files, state) immediately; schedule stale/missing work.

        scan(publish, rescan) may publish metadata before extracting descriptions,
        so the first listing doesn't wait for every archive to be opened.
        """
        path = self._path(key)
        generation = self._read(path + '.generation')
        data = self._snapshot(path + '.json')
        fresh = (data.get('generation') == generation
                 and time.time() - data.get('checked_at', 0) < self.ttl)
        if not fresh:
            with self.lock:
                if key not in self.jobs:
                    self.jobs.add(key)
                    try:
                        self.pool.submit(self._run_refresh, key, scan)
                    except RuntimeError:
                        self.jobs.discard(key)
        files = []
        for row in data.get('files', []):
            row = dict(row)
            row['mtime'] = datetime.datetime.fromisoformat(row['mtime'])
            files.append(row)
        return files, {'ready': data.get('ready', False),
                       'pending': not fresh,
                       'error': data.get('error', False)}

    def _run_refresh(self, key, scan):
        errors = []
        try:
            # ANetBBS monkey-patches threading under eventlet. A stdlib
            # executor then uses green threads, which still block the web
            # hub during filesystem I/O. Offload that work to real threads.
            if self.native_offload is not None:
                self.native_offload(self._refresh, key, scan, errors)
            else:
                self._refresh(key, scan, errors)
        finally:
            try:
                # Eventlet logging locks belong to this thread's hub. Native
                # tpool workers must return errors, never acquire those locks.
                for message, exc_info in errors + getattr(scan, 'deferred_errors', []):
                    log.error(message, exc_info=exc_info)
            finally:
                with self.lock:
                    self.jobs.discard(key)

    def _refresh(self, key, scan, errors):
        fd = None
        try:
            os.makedirs(self.root, exist_ok=True)
            path = self._path(key)
            fd = os.open(path + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # Another web worker is already scanning this area.
            generation = self._read(path + '.generation')
            data = self._snapshot(path + '.json')
            # A different process may have finished while this job was queued.
            if (data.get('generation') == generation
                    and time.time() - data.get('checked_at', 0) < self.ttl):
                return

            def publish(files):
                if self._read(path + '.generation') != generation:
                    return  # A mutation happened during the scan; retry later.
                rows = [dict(row, mtime=row['mtime'].isoformat()) for row in files]
                self._write(path + '.json', {
                    'files': rows, 'ready': True, 'error': False,
                    'checked_at': time.time(), 'generation': generation})

            try:
                rescan = (generation != data.get('generation')
                          and bool(generation.get('rescan')))
                publish(scan(publish, rescan))
            except Exception:
                errors.append(('File listing refresh failed for ' + key, sys.exc_info()))
                # Keep the last good listing; throttle retries for offline NASes.
                data = self._snapshot(path + '.json')
                data.update(checked_at=time.time(), generation=generation, error=True)
                self._write(path + '.json', data)
        except OSError:
            errors.append(('Cannot write local file listing cache', sys.exc_info()))
        finally:
            if fd is not None:
                os.close(fd)
