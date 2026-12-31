"""anetbbs/file_hash.py: checksums anyone may ask for, without writing to
disk or reading a large file again each time."""
import hashlib
import os
import tempfile
import threading
import unittest
from unittest import mock

from anetbbs import file_hash as fh


class FileHashTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, 'releases')
        os.mkdir(self.dir)
        self.outside = os.path.join(tmp.name, 'private')
        self.path = os.path.join(self.dir, 'a.tar.gz')
        self._write(self.path, b'one')
        fh._cache.clear()

    @staticmethod
    def _write(path, data):
        with open(path, 'wb') as f:
            f.write(data)

    def _reads(self):
        return mock.patch.object(fh.hashlib, 'sha256', wraps=hashlib.sha256)

    def test_a_file_is_read_once_until_it_changes(self):
        with self._reads() as reads:
            for _ in range(5):
                self.assertEqual(fh.published_sha256(self.path),
                                 hashlib.sha256(b'one').hexdigest())
            count = reads.call_count - 5        # ours, just above
            self.assertEqual(count, 1)
        self._write(self.path, b'two!')
        self.assertEqual(fh.published_sha256(self.path),
                         hashlib.sha256(b'two!').hexdigest())
        self.assertEqual(os.listdir(self.dir), ['a.tar.gz'])

    def test_same_size_and_mtime_but_replaced_is_noticed(self):
        old = os.stat(self.path)
        fh.sha256_of_file(self.path)
        self._write(self.path + '.new', b'TWO')
        os.utime(self.path + '.new', ns=(old.st_atime_ns, old.st_mtime_ns))
        os.replace(self.path + '.new', self.path)
        self.assertEqual(fh.sha256_of_file(self.path),
                         hashlib.sha256(b'TWO').hexdigest())

    def test_many_at_once_read_the_file_once(self):
        self._write(self.path, b'x' * (3 * 1024 * 1024))
        got = []
        with self._reads() as reads:
            threads = [threading.Thread(
                target=lambda: got.append(fh.sha256_of_file(self.path)))
                for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(reads.call_count, 1)
        self.assertEqual(len(got), 8)
        self.assertEqual(len(set(got)), 1)

    def test_a_file_still_being_uploaded_gets_no_checksum(self):
        def grow():
            with open(self.path, 'ab') as f:
                f.write(b'more')
        real = fh.time.sleep
        calls = []

        def once(seconds):
            if not calls:
                calls.append(1)
                grow()
            real(seconds)
        with mock.patch.object(fh.time, 'sleep', side_effect=once):
            self.assertIsNone(fh.sha256_of_file(self.path))
        self.assertEqual(len(fh._cache), 0)

    def test_the_published_checksum_wins(self):
        for text in ('%s  a.tar.gz\n', 'SHA256 (a.tar.gz) = %s\n', '%s'):
            self._write(self.path + '.sha256', (text % ('AB' * 32)).encode())
            self.assertEqual(fh.published_sha256(self.path), 'ab' * 32)

    def test_a_useless_checksum_file_is_ignored(self):
        for data in (b'', b'deadbeef  a.tar.gz', b'\xff\xfe junk', b'a' * 65):
            self._write(self.path + '.sha256', data)
            self.assertEqual(fh.published_sha256(self.path),
                             hashlib.sha256(b'one').hexdigest())

    @unittest.skipIf(os.name == 'nt', 'symlinks need rights on Windows')
    def test_a_checksum_file_linking_elsewhere_is_not_followed(self):
        self._write(self.outside, b'c' * 64)
        os.symlink(self.outside, self.path + '.sha256')
        self.assertEqual(fh.published_sha256(self.path),
                         hashlib.sha256(b'one').hexdigest())

    def test_a_missing_file(self):
        self.assertIsNone(fh.published_sha256(self.path + 'x'))

    def test_the_memory_is_bounded(self):
        with mock.patch.object(fh, '_CACHE_MAX', 2):
            for n in range(4):
                p = os.path.join(self.dir, f'{n}.zip')
                self._write(p, b'%d' % n)
                fh.sha256_of_file(p)
        self.assertEqual(len(fh._cache), 2)


if __name__ == '__main__':
    unittest.main()
