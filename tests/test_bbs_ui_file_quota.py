"""Regression tests for the daily file download quota (FR: Firehawke,
2026-07-24) actually being enforced in the ANSI telnet/SSH terminal's
single-file download path -- anetbbs.features.bbs_ui.BBSMenuUI.
_download_file(). See anetbbs/features/file_quota.py for the tier-
resolution rule, and tests/test_file_quota.py for the helper-module-
level coverage; this file proves the wiring at the actual call site,
same relationship test_petscii_file_download.py has to the PETSCII
download path.
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod


class _FakeSession:
    def __init__(self, user, responses, caller_log_id=None):
        self.user = user
        self._responses = list(responses)
        self.written = []
        # Real gap found live (broader logging audit, 2026-10-26):
        # _download_file() originally wrote its file_download
        # UserActivity row directly instead of through
        # Session._log_activity(), so it never set caller_log_id and
        # never showed up in the admin caller-log drill-down. This
        # fake mirrors the real method's signature/behavior (same
        # import, same fields) so tests can confirm the real call site
        # now gets that correlation for free.
        self._caller_log_id = caller_log_id
        self._proto = 'telnet'

    async def write(self, text):
        self.written.append(text)

    async def read_line(self, prompt=''):
        if prompt:
            await self.write(prompt)
        if not self._responses:
            raise AssertionError(
                f'_FakeSession.read_line() called with prompt={prompt!r} but '
                'the scripted response queue is empty')
        return self._responses.pop(0)

    def transcript(self):
        return ''.join(self.written)

    def _log_activity(self, activity_type, details=None):
        from anetbbs.models import db, UserActivity
        from anetbbs.features.bbs_ui import _app
        if not self.user:
            return
        with _app().app_context():
            db.session.add(UserActivity(
                user_id=self.user.get('id'), activity_type=activity_type,
                details=details, service=self._proto,
                caller_log_id=self._caller_log_id))
            db.session.commit()


class BbsUiFileQuotaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.bbs_ui_quota_test.db')
        if os.path.exists(cls._tmp_db):
            os.remove(cls._tmp_db)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'

        from anetbbs.web_app import create_app
        from anetbbs.models import db
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            path = cls._tmp_db + suffix
            if os.path.exists(path):
                os.remove(path)

    def _patched_app(self):
        return patch('anetbbs.features.bbs_ui._app', return_value=self.app)

    def setUp(self):
        from anetbbs.models import db, FileArea
        storage = tempfile.TemporaryDirectory(prefix='bbs-ui-quota-')
        self.addCleanup(storage.cleanup)
        root = Path(storage.name)
        self._public = root / 'public'
        self._public.mkdir()
        config = patch.dict(self.app.config, DATA_DIR=str(root / 'data'),
                            UPLOADS_DIR=str(root / 'uploads'))
        config.start()
        self.addCleanup(config.stop)
        # Match the real area browser: its files carry an area ID and live
        # in that area's public storage, separate from private quarantine.
        with self.app.app_context():
            area = FileArea(name='Terminal quota test', tag=root.name,
                            storage_path=str(self._public), is_active=True,
                            min_access_level=0, is_sysop_only=False)
            db.session.add(area)
            db.session.commit()
            self._area_id = area.id

    def _file(self, name, size=100):
        path = self._public / name
        path.write_bytes(b'x' * size)
        return {'name': name, 'size': size, 'path': str(path),
                'area_id_for_web': self._area_id}

    def _make_tiered_user(self, username, level, quota_bytes):
        from anetbbs.models import db, User, FileQuotaTier
        with self.app.app_context():
            db.session.add(FileQuotaTier(min_access_level=level,
                                         daily_quota_bytes=quota_bytes))
            u = User(username=username, email=f'{username}@example.com',
                    password_hash='x', is_admin=False, access_level=level)
            db.session.add(u)
            db.session.commit()
            return {'id': u.id, 'username': username, 'access_level': level}

    def test_terminal_download_blocked_over_quota(self):
        from anetbbs.features.bbs_ui import BBSMenuUI

        user_dict = self._make_tiered_user('termquota1', 21, 50)  # 50-byte quota

        f = self._file('big.bin')  # bigger than the 50-byte quota
        session = _FakeSession(user_dict, ['X', ''])
        ui = BBSMenuUI(session)

        with patch('anetbbs.features.xfer.send_file',
                  new_callable=AsyncMock) as mock_send, \
             self._patched_app():
            asyncio.run(ui._download_file(f, 'http://web', ['xmodem']))

        mock_send.assert_not_called()
        self.assertIn('quota', session.transcript().lower())

        with self.app.app_context():
            from anetbbs.models import FileQuotaUsage
            row = FileQuotaUsage.query.filter_by(user_id=user_dict['id']).first()
            self.assertEqual(row.bytes_used_today if row else 0, 0,
                             'a rejected download must not consume the quota')
            from anetbbs.models import UserActivity
            self.assertEqual(UserActivity.query.filter_by(
                user_id=user_dict['id'], activity_type='file_download').count(), 0)

    def test_terminal_download_allowed_under_quota_and_consumes(self):
        from anetbbs.features.bbs_ui import BBSMenuUI

        user_dict = self._make_tiered_user('termquota2', 22, 1_000_000)

        f = self._file('small.bin')
        session = _FakeSession(user_dict, ['X', ''], caller_log_id=4321)
        ui = BBSMenuUI(session)

        snapshots = []
        async def send(_session, path, protocol):
            self.assertIs(_session, session)
            self.assertEqual(protocol, 'xmodem')
            self.assertNotEqual(path, f['path'])
            self.assertEqual(Path(path).read_bytes(), b'x' * 100)
            snapshots.append(path)
            return True

        from anetbbs.features.file_quota import consume_quota
        with patch('anetbbs.features.xfer.send_file',
                  new_callable=AsyncMock, side_effect=send) as mock_send, \
             patch('anetbbs.features.file_quota.consume_quota',
                   wraps=consume_quota) as consume, \
             self._patched_app():
            asyncio.run(ui._download_file(f, 'http://web', ['xmodem']))

        mock_send.assert_called_once()
        mock_send.assert_awaited_once()
        consume.assert_called_once_with(user_dict, 100)
        self.assertFalse(Path(snapshots[0]).exists())
        self.assertEqual(Path(f['path']).read_bytes(), b'x' * 100)

        with self.app.app_context():
            from anetbbs.models import FileQuotaUsage
            row = FileQuotaUsage.query.filter_by(user_id=user_dict['id']).first()
            self.assertIsNotNone(row)
            self.assertEqual(row.bytes_used_today, 100)

        # Real gap found live (2026-09-29, building anetbbs-monitor's stats
        # panel): 'file_download' was documented in UserActivity's own
        # docstring as a common activity_type but never actually written
        # anywhere -- this is the terminal ZMODEM/YMODEM/XMODEM download
        # path's half of the fix.
        with self.app.app_context():
            from anetbbs.models import UserActivity
            activity = UserActivity.query.filter_by(
                user_id=user_dict['id'], activity_type='file_download').first()
            self.assertIsNotNone(
                activity, 'a successful terminal download must log a '
                'file_download UserActivity row')
            self.assertEqual(activity.user_id, user_dict['id'])
            # Second real gap (broader logging audit, 2026-10-26): the
            # row must be correlated to the session's CallerLog via
            # caller_log_id, or it never shows up in the admin
            # caller-log drill-down -- the original direct-insert
            # version left this unset.
            self.assertEqual(activity.caller_log_id, 4321)
            self.assertEqual(UserActivity.query.filter_by(
                user_id=user_dict['id'], activity_type='file_download').count(), 1)

    def test_terminal_failed_download_does_not_consume_quota(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        from anetbbs.features.file_quota import consume_quota
        from anetbbs.models import FileQuotaUsage, UserActivity
        user = self._make_tiered_user('termquota3', 23, 1_000_000)
        file = self._file('failed.bin')
        for attempt, failure in enumerate((False, OSError('synthetic send failure')), 1):
            with self.subTest(failure=str(failure)):
                session = _FakeSession(user, ['X', ''], caller_log_id=5432)
                snapshots = []
                async def send(_session, path, protocol):
                    self.assertEqual(Path(path).read_bytes(), b'x' * 100)
                    snapshots.append(path)
                    if isinstance(failure, Exception):
                        raise failure
                    return failure
                with patch('anetbbs.features.xfer.send_file', new_callable=AsyncMock,
                           side_effect=send) as transport, \
                        patch('anetbbs.features.file_quota.consume_quota',
                              wraps=consume_quota) as consume, self._patched_app():
                    asyncio.run(BBSMenuUI(session)._download_file(file, 'http://web', ['xmodem']))
                transport.assert_awaited_once()
                consume.assert_not_called()
                self.assertIn('Transfer failed or cancelled', session.transcript())
                if snapshots[0] != file['path']:
                    self.assertFalse(Path(snapshots[0]).exists())
                self.assertEqual(Path(file['path']).read_bytes(), b'x' * 100)
                with self.app.app_context():
                    row = FileQuotaUsage.query.filter_by(user_id=user['id']).first()
                    self.assertEqual(row.bytes_used_today if row else 0, 0)
                    # main records the attempt even when the transport fails.
                    activity = UserActivity.query.filter_by(
                        user_id=user['id'], activity_type='file_download').all()
                    self.assertEqual(len(activity), attempt)
                    self.assertTrue(all(row.caller_log_id == 5432 for row in activity))

    def test_batch_counts_only_completed_files_and_stops_over_quota(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        from anetbbs.features.file_quota import consume_quota
        from anetbbs.models import FileQuotaUsage, UserActivity
        user = self._make_tiered_user('termquota4', 24, 250)
        files = [self._file('complete.bin'), self._file('failed.bin'),
                 self._file('over-quota.bin', 200)]
        session = _FakeSession(user, ['X', ''])
        snapshots = []
        async def send(_session, path, protocol):
            self.assertEqual(Path(path).read_bytes(), b'x' * 100)
            snapshots.append(path)
            return len(snapshots) == 1
        with patch('anetbbs.features.xfer.send_file', new_callable=AsyncMock,
                   side_effect=send) as transport, \
                patch('anetbbs.features.file_quota.consume_quota',
                      wraps=consume_quota) as consume, self._patched_app():
            asyncio.run(BBSMenuUI(session)._batch_download(files, 'http://web', ['xmodem']))
        self.assertEqual(transport.await_count, 2)
        consume.assert_called_once_with(user, 100)
        self.assertIn('Stopping batch', session.transcript())
        for path, file in zip(snapshots, files):
            if path != file['path']:
                self.assertFalse(Path(path).exists())
        with self.app.app_context():
            row = FileQuotaUsage.query.filter_by(user_id=user['id']).one()
            self.assertEqual(row.bytes_used_today, 100)
            self.assertEqual(UserActivity.query.filter_by(
                user_id=user['id'], activity_type='file_download').count(), 0)

    def test_sysop_queue_explains_failed_upgrade_without_querying_legacy_columns(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        session = _FakeSession({'id': 1, 'is_admin': True}, [''])
        ui = BBSMenuUI(session)
        ui._sysop_record_list = AsyncMock()
        warning = 'File uploads are disabled: file queue upgrade needs administrator attention.'
        with patch.dict(self.app.config, FILE_QUEUE_MIGRATION_FAILED=True,
                        FILE_QUEUE_MIGRATION_WARNING=warning), self._patched_app():
            asyncio.run(ui.sysop_file_queue())
        ui._sysop_record_list.assert_not_awaited()
        self.assertIn(warning, session.transcript())


if __name__ == '__main__':
    unittest.main()
