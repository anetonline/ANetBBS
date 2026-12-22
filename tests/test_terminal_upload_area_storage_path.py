"""Terminal-storage regression fixtures using actual publication policy.

Use real User/FileArea configuration and the common publication path.
Transport remains mocked; CLEAN is an explicit unit-test scanner result.
"""
import asyncio
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from anetbbs.features.bbs_ui import BBSMenuUI


class _FakeSession:
    def __init__(self, user, protocol_choice, description=''):
        self._answers = iter([protocol_choice, description])
        self.written = []
        self.user = user

    async def write(self, text):
        self.written.append(text)

    async def read_line(self, prompt=''):
        return next(self._answers, '')


def _make_menu():
    return object.__new__(BBSMenuUI)


class TerminalUploadStoragePathTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.models import db, FileArea, User
        root = Path(tempfile.mkdtemp(prefix='terminal-storage-fixture-'))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.recv_tmpdir = root / 'received'
        self.area_storage = root / 'area'
        self.generic_uploads = root / 'uploads'
        self.private_data = root / 'data'
        for directory in (self.recv_tmpdir, self.area_storage,
                          self.generic_uploads, self.private_data):
            directory.mkdir()
        runtime = patch.multiple(
            cfg_mod.TestingConfig,
            SQLALCHEMY_DATABASE_URI='sqlite:///' + str(root / 'test.db'),
            DATA_DIR=str(self.private_data),
            UPLOADS_DIR=str(self.generic_uploads),
            INSTALL_DIR=str(root),
        )
        runtime.start()
        self.addCleanup(runtime.stop)
        environment = patch.dict(os.environ, {'FLASK_ENV': 'testing'})
        environment.start()
        self.addCleanup(environment.stop)
        from anetbbs.web_app import create_app
        self.app = create_app('testing')
        self.app.config.update(
            TESTING=True, FILE_UPLOADS_ENABLED=True,
            FILE_MOD_QUEUE_ENABLED=False, FILE_UPLOAD_MIN_ACCESS_LEVEL=0,
            ALLOWED_EXTENSIONS={'txt', 'zip'}, UPLOAD_MAX_SIZE=1024 * 1024,
        )
        self.addCleanup(self._close_app)
        with self.app.app_context():
            db.create_all()
            user = User(username='terminalstorage', email='terminalstorage@example.invalid',
                        password_hash='x', access_level=10, is_admin=False,
                        is_active=True, is_locked=False, is_verified=True)
            area = FileArea(tag='TERMINAL.STORAGE', name='Terminal storage',
                            storage_path=str(self.area_storage), is_active=True,
                            min_access_level=0, is_sysop_only=False,
                            upload_permission='users', network_id=None)
            db.session.add_all([user, area])
            db.session.commit()
            self.user_id, self.area_id = user.id, area.id
        app_patch = patch('anetbbs.features.bbs_ui._app', return_value=self.app)
        app_patch.start()
        self.addCleanup(app_patch.stop)

    def _close_app(self):
        from anetbbs.models import db
        cache = self.app.extensions.pop('file_listing_cache', None)
        if cache:
            cache.pool.shutdown(wait=True)
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def _make_received_file(self, name, content=b'hello world'):
        path = self.recv_tmpdir / name
        path.write_bytes(content)
        return path

    def _session(self, description=''):
        return _FakeSession({'id': self.user_id, 'username': 'terminalstorage',
                             'access_level': 10}, 'Z', description)

    def test_disk_backed_area_saves_under_storage_path_with_attribution(self):
        """Keep the original filesystem regression and require one public attribution row."""
        from anetbbs.features.virus_scan import ScanResult
        from anetbbs.models import FileUpload
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            archive.writestr('README.txt', 'Harmless terminal storage fixture.\n')
        content = payload.getvalue()
        name = 'anetmrc_v1.3.9.zip'
        source = self._make_received_file(name, content)
        menu = _make_menu()
        menu.session = self._session()

        async def receive(session, protocol):
            self.assertIs(session, menu.session)
            self.assertEqual(protocol, 'zmodem')
            return [(name, str(source))]

        async def go():
            with patch('anetbbs.features.xfer.recv_file', receive), \
                    patch('anetbbs.features.virus_scan.scan_path',
                          return_value=ScanResult(False, '', 'clean', True)) as scanner:
                await menu._upload_terminal_file(
                    area_id=self.area_id, uploads_dir=str(self.generic_uploads),
                    protos=['zmodem'], storage_path=str(self.area_storage))
                scanner.assert_called_once()

        asyncio.run(go())
        destination = self.area_storage / name
        self.assertTrue(destination.is_file(),
                        "file must land under the configured area's own storage_path")
        self.assertEqual(destination.read_bytes(), content)
        self.assertEqual(os.listdir(self.generic_uploads), [],
                         'disk-backed uploads must not land in generic uploads')
        self.assertFalse(source.exists())
        with self.app.app_context():
            records = FileUpload.query.all()
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertTrue(record.is_public)
            # Resolved: on macOS the temp folder is under /var, a link to
            # /private/var, and the stored path is the resolved one.
            self.assertEqual(os.path.realpath(record.file_path), os.path.realpath(destination))
            self.assertEqual(record.original_filename, name)
            self.assertEqual(record.uploader_id, self.user_id)
            self.assertEqual(record.file_area_id, self.area_id)

    def test_top_level_area_without_storage_path_unchanged(self):
        from anetbbs.features.virus_scan import ScanResult
        from anetbbs.models import FileUpload
        content = b'hello world'
        source = self._make_received_file('notes.txt', content)
        menu = _make_menu()
        menu.session = self._session('test upload')

        async def receive(session, protocol):
            self.assertIs(session, menu.session)
            self.assertEqual(protocol, 'zmodem')
            return [('notes.txt', str(source))]

        async def go():
            with patch('anetbbs.features.xfer.recv_file', receive), \
                    patch('anetbbs.features.virus_scan.scan_path',
                          return_value=ScanResult(False, '', 'clean', True)) as scanner:
                await menu._upload_terminal_file(
                    area_id=None, uploads_dir=str(self.generic_uploads),
                    protos=['zmodem'], storage_path='')
                scanner.assert_called_once()

        asyncio.run(go())
        self.assertEqual(os.listdir(self.area_storage), [])
        self.assertFalse(source.exists())
        with self.app.app_context():
            records = FileUpload.query.all()
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertTrue(record.is_public)
            self.assertEqual(record.original_filename, 'notes.txt')
            self.assertTrue(os.path.realpath(record.file_path).startswith(
                os.path.realpath(self.generic_uploads) + os.sep))
            destination = Path(record.file_path)
            self.assertEqual(destination.parent.resolve(), Path(self.generic_uploads).resolve())
            self.assertEqual(destination.name, record.filename)
            self.assertEqual(destination.suffix, '.txt')
            self.assertTrue(destination.is_file())
            self.assertEqual(destination.read_bytes(), content)
            self.assertEqual(record.uploader_id, self.user_id)
            self.assertIsNone(record.file_area_id)


if __name__ == '__main__':
    unittest.main()
