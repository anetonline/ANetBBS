"""Opt-in SMTP shutdown, real loopback frames and synthetic SQLite storage."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from anetbbs.mail import smtp_server as smtp


class SmtpShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from flask import Flask
        from sqlalchemy.pool import NullPool
        from anetbbs.models import db, MailConfig, User

        self.temporary = tempfile.TemporaryDirectory(prefix='smtp-shutdown-')
        self.root = Path(self.temporary.name)
        self.app = Flask('synthetic-smtp-shutdown')
        self.app.config.update(SQLALCHEMY_DATABASE_URI=f'sqlite:///{self.root / "mail.db"}',
            SQLALCHEMY_ENGINE_OPTIONS={'poolclass': NullPool}, TESTING=True,
            SECRET_KEY='synthetic-shutdown-test')
        db.init_app(self.app)
        with self.app.app_context():
            db.create_all()
            db.session.add(User(username='recipient', email='recipient@example.invalid',
                password_hash='!', email_enabled=True, email_local_part='recipient',
                is_active=True, is_locked=False, is_verified=True, access_level=100))
            db.session.add(MailConfig(id=1, enabled=True, domain='bbs.example.invalid',
                min_access_level=100, max_message_size=1048576, max_recipients=1,
                max_attachments=0, mailbox_quota_bytes=10485760))
            db.session.commit()
        self.patches = [patch.object(smtp, '_flask_app', return_value=self.app),
                        patch.object(smtp, '_dnsbl_check', return_value=False)]
        for item in self.patches:
            item.start()
        self.coordinator = smtp.SmtpShutdownCoordinator()
        await self.coordinator.start('127.0.0.1', 0)
        self.address = self.coordinator.address[:2]
        self.writers = []
        self.releases = []

    async def asyncTearDown(self):
        from anetbbs.models import db
        for release in self.releases:
            release.set()
        for writer in self.writers:
            writer.close()
        await asyncio.wait_for(self.coordinator.finish(), 5)
        for item in reversed(self.patches):
            item.stop()
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temporary.cleanup()

    async def reply(self, reader):
        return (await asyncio.wait_for(reader.readline(), 10)).decode().strip()

    async def command(self, reader, writer, text):
        writer.write((text + '\r\n').encode())
        await writer.drain()
        return await self.reply(reader)

    async def connect(self, address=None):
        reader, writer = await asyncio.open_connection(*(address or self.address))
        self.writers.append(writer)
        self.assertTrue((await self.reply(reader)).startswith('220'))
        return reader, writer

    async def mail(self, address=None, sender='friend@example.invalid'):
        reader, writer = await self.connect(address)
        self.assertTrue((await self.command(reader, writer, 'EHLO lab.invalid')).startswith('250'))
        self.assertTrue((await self.command(reader, writer, f'MAIL FROM:<{sender}>')).startswith('250'))
        return reader, writer

    async def data(self, reader, writer):
        self.assertTrue((await self.command(reader, writer,
            'RCPT TO:<recipient@bbs.example.invalid>')).startswith('250'))
        self.assertTrue((await self.command(reader, writer, 'DATA')).startswith('354'))

    async def body(self, writer):
        writer.write(b'From: friend@example.invalid\r\nTo: recipient@bbs.example.invalid\r\n'
                     b'Subject: Synthetic shutdown\r\n\r\nsynthetic-body\r\n.\r\n')
        await writer.drain()

    async def until(self, predicate):
        deadline = asyncio.get_running_loop().time() + 10
        while not predicate():
            self.assertLess(asyncio.get_running_loop().time(), deadline, 'Barrier timed out')
            await asyncio.sleep(.005)

    def rows(self):
        with closing(sqlite3.connect(self.root / 'mail.db')) as connection:
            return connection.execute('SELECT body,status FROM internet_mail ORDER BY id').fetchall()

    def held_persist(self):
        original = smtp._persist
        started, release = threading.Event(), threading.Event()
        self.releases.append(release)
        def persist(*args, **kwargs):
            from flask import current_app
            started.set()
            if not release.wait(5):
                raise RuntimeError('Test worker was not released')
            self.assertIs(current_app._get_current_object(), self.app)
            return original(*args, **kwargs)
        return patch.object(smtp, '_persist', side_effect=persist), started, release

    async def test_mail_accepted_before_shutdown_can_finish_rcpt_data_and_reply(self):
        reader, writer = await self.mail()
        self.coordinator.request_shutdown()
        finishing = asyncio.create_task(self.coordinator.finish())
        await self.data(reader, writer)
        self.assertFalse(finishing.done())
        await self.body(writer)
        self.assertTrue((await self.reply(reader)).startswith('250'))
        self.assertEqual(await self.reply(reader), '')
        await asyncio.wait_for(finishing, 2)
        self.assertEqual(len(self.rows()), 1)
        self.assertIn('synthetic-body', self.rows()[0][0])

    async def test_null_sender_is_an_admitted_transaction(self):
        reader, writer = await self.mail(sender='')
        self.coordinator.request_shutdown()
        await self.data(reader, writer)
        await self.body(writer)
        self.assertTrue((await self.reply(reader)).startswith('250'))
        self.assertEqual(await self.reply(reader), '')
        await self.coordinator.finish()
        self.assertEqual(len(self.rows()), 1)

    async def test_idle_session_and_new_connections_are_refused(self):
        reader, _ = await self.connect()
        self.coordinator.request_shutdown()
        self.assertTrue((await self.reply(reader)).startswith('421'))
        self.assertEqual(await self.reply(reader), '')
        await self.coordinator.finish()
        with self.assertRaises(OSError):
            await asyncio.open_connection(*self.address)
        self.assertEqual(self.rows(), [])

    async def test_new_mail_during_shutdown_is_not_a_second_transaction(self):
        reader, writer = await self.mail()
        self.coordinator.request_shutdown()
        self.assertTrue((await self.command(reader, writer,
            'MAIL FROM:<second@example.invalid>')).startswith('421'))
        self.assertEqual(await self.reply(reader), '')
        await self.coordinator.finish()
        self.assertEqual(self.rows(), [])

    async def test_noop_cannot_hold_a_transaction_open_through_shutdown(self):
        # Audit after v1.1.95: NOOP used to answer 250 and keep the
        # session (and the shutdown) waiting indefinitely.
        reader, writer = await self.mail()
        self.coordinator.request_shutdown()
        self.assertTrue((await self.command(reader, writer, 'NOOP')).startswith('421'))
        self.assertEqual(await self.reply(reader), '')
        await asyncio.wait_for(self.coordinator.finish(), 2)

    async def test_rset_finishes_the_admitted_transaction_without_opening_another(self):
        reader, writer = await self.mail()
        self.coordinator.request_shutdown()
        self.assertTrue((await self.command(reader, writer, 'RSET')).startswith('250'))
        self.assertEqual(await self.reply(reader), '')
        await self.coordinator.finish()
        self.assertEqual(self.rows(), [])

    async def test_native_persist_is_counted_until_commit_and_final_response(self):
        held, started, release = self.held_persist()
        with held:
            reader, writer = await self.mail()
            await self.data(reader, writer)
            await self.body(writer)
            await self.until(started.is_set)
            finishing = asyncio.create_task(self.coordinator.finish())
            await asyncio.sleep(.02)
            self.assertFalse(finishing.done())
            self.assertEqual(self.coordinator.active_workers, 1)
            self.assertEqual(self.rows(), [])
            release.set()
            self.assertTrue((await self.reply(reader)).startswith('250'))
            self.assertEqual(await self.reply(reader), '')
            await asyncio.wait_for(finishing, 2)
        self.assertEqual(len(self.rows()), 1)

    async def test_cancelled_session_does_not_release_its_native_worker(self):
        held, started, release = self.held_persist()
        with held:
            reader, writer = await self.mail()
            await self.data(reader, writer)
            await self.body(writer)
            await self.until(started.is_set)
            session = next(iter(self.coordinator._sessions))
            session.cancel()
            await asyncio.gather(session, return_exceptions=True)
            finishing = asyncio.create_task(self.coordinator.finish())
            await asyncio.sleep(.02)
            self.assertFalse(finishing.done())
            self.assertEqual(self.coordinator.active_workers, 1)
            release.set()
            await asyncio.wait_for(finishing, 2)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(await self.reply(reader), '')

    async def test_session_deadline_still_applies_but_retains_native_work(self):
        held, started, release = self.held_persist()
        # The session's lifetime limit expires on the test's signal, once the
        # message is being stored, rather than after a short real timeout
        # that a slow CI machine could use up during the handshake. The
        # server's own TimeoutError handling still runs.
        marker = 987654.25
        expire = asyncio.Event()
        real_wait_for = asyncio.wait_for

        async def lifetime_wait_for(aw, timeout):
            if timeout != marker:
                return await real_wait_for(aw, timeout)
            task = asyncio.ensure_future(aw)
            expiry = asyncio.ensure_future(expire.wait())
            await asyncio.wait({task, expiry}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                expiry.cancel()
                return task.result()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise asyncio.TimeoutError

        with held, patch.object(smtp, 'MAX_SESSION_SECONDS', marker), \
                patch.object(smtp.asyncio, 'wait_for', lifetime_wait_for):
            reader, writer = await self.mail()
            await self.data(reader, writer)
            await self.body(writer)
            await self.until(started.is_set)
            expire.set()
            await self.until(lambda: self.coordinator.active_sessions == 0)
            self.assertEqual(self.coordinator.active_workers, 1)
            finishing = asyncio.create_task(self.coordinator.finish())
            await asyncio.sleep(.02)
            self.assertFalse(finishing.done())
            release.set()
            await asyncio.wait_for(finishing, 2)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(await self.reply(reader), '')

    async def test_connection_and_command_limits_are_preserved(self):
        reader, writer = await self.connect()
        for limit in ('MAX_CONCURRENT_SESSIONS', 'MAX_SESSIONS_PER_IP'):
            with patch.object(smtp, limit, 1):
                refused, connection = await asyncio.open_connection(*self.address)
                self.writers.append(connection)
                self.assertTrue((await self.reply(refused)).startswith('421'))
        with patch.object(smtp, 'MAX_COMMANDS_PER_SESSION', 1):
            self.assertTrue((await self.command(reader, writer, 'EHLO lab.invalid')).startswith('250'))
            self.assertTrue((await self.command(reader, writer, 'NOOP')).startswith('421'))

    async def test_disabled_config_keeps_legacy_after_environment_changes(self):
        from anetbbs.config import TestingConfig
        for value in ('1', 'true', 'YES'):
            with patch.object(TestingConfig, 'ANETBBS_GRACEFUL_SHUTDOWN', False), \
                    patch.dict(os.environ, {'ANETBBS_GRACEFUL_SHUTDOWN': value,
                                           'FLASK_ENV': 'testing'}), \
                    patch.object(smtp, '_serve_legacy', new_callable=AsyncMock) as legacy:
                await smtp.serve()
                legacy.assert_awaited_once_with()

    async def test_enabled_config_uses_coordinator_after_environment_changes(self):
        from anetbbs.config import TestingConfig
        for value in ('', '0', 'false'):
            with patch.object(TestingConfig, 'ANETBBS_GRACEFUL_SHUTDOWN', True), \
                    patch.dict(os.environ, {'ANETBBS_GRACEFUL_SHUTDOWN': value, 'FLASK_ENV': 'testing',
                    'SMTP_LISTEN_HOST': '127.0.0.1', 'SMTP_LISTEN_PORT': '0'}), \
                    patch.object(smtp, '_serve_legacy', new_callable=AsyncMock) as legacy:
                started = []
                def ready(coordinator):
                    started.append(coordinator)
                    coordinator.request_shutdown()
                await smtp.serve(install_signal_handlers=False, ready_callback=ready)
                legacy.assert_not_awaited()
                self.assertEqual(len(started), 1)
                self.assertTrue(started[0].closing)

    async def test_serve_cancellation_waits_for_accepted_native_work(self):
        coordinator = smtp.SmtpShutdownCoordinator()
        ready = asyncio.Event()
        held, started, release = self.held_persist()
        with held, patch.dict(os.environ, {
                'SMTP_LISTEN_HOST': '127.0.0.1', 'SMTP_LISTEN_PORT': '0'}):
            serving = asyncio.create_task(smtp.serve(coordinator=coordinator,
                install_signal_handlers=False, ready_callback=lambda _: ready.set()))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                reader, writer = await self.mail(coordinator.address[:2])
                await self.data(reader, writer)
                await self.body(writer)
                await self.until(started.is_set)
                serving.cancel()
                await self.until(lambda: coordinator.closing)
                self.assertFalse(serving.done())
                self.assertEqual(coordinator.active_workers, 1)
                release.set()
                self.assertTrue((await self.reply(reader)).startswith('250'))
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(serving, 2)
            finally:
                release.set()
                await coordinator.finish()
        self.assertEqual(len(self.rows()), 1)


class ShutdownConfigTests(unittest.TestCase):
    def test_flag_is_false_by_default_and_read_once_at_import(self):
        # A fresh process avoids replacing Config/TestingConfig objects that
        # other suites may already use. Do not read a developer's .env file.
        code = """
import json
import os
from unittest.mock import patch
with patch('dotenv.load_dotenv'):
    import anetbbs.config as config
before = config.Config.ANETBBS_GRACEFUL_SHUTDOWN
os.environ['ANETBBS_GRACEFUL_SHUTDOWN'] = 'false' if before else 'true'
print(json.dumps([before, config.Config.ANETBBS_GRACEFUL_SHUTDOWN,
                  config.get_config('testing').ANETBBS_GRACEFUL_SHUTDOWN]))
"""
        for value, expected in ((None, False), ('', False), ('0', False), ('false', False),
                                ('1', True), ('true', True), ('YES', True)):
            with self.subTest(value=value):
                environment = dict(os.environ)
                environment.pop('ANETBBS_GRACEFUL_SHUTDOWN', None)
                if value is not None:
                    environment['ANETBBS_GRACEFUL_SHUTDOWN'] = value
                result = subprocess.run([sys.executable, '-c', code], env=environment,
                    cwd=Path(__file__).resolve().parents[1], check=True,
                    capture_output=True, text=True, timeout=10)
                self.assertEqual(json.loads(result.stdout), [expected] * 3)


class SmtpAdmissionParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_listeners_keep_connection_limits_replies_and_bind_log(self):
        original_start = asyncio.start_server
        for mode in ('legacy', 'coordinator'):
            for limit in ('global', 'per_ip'):
                with self.subTest(mode=mode, limit=limit):
                    ready, handled = asyncio.Event(), asyncio.Event()
                    addresses, writers = [], []
                    serving = coordinator = None

                    async def start(callback, **kwargs):
                        server = await original_start(callback, **kwargs)
                        addresses.append(server.sockets[0].getsockname()[:2])
                        ready.set()
                        return server

                    async def handle(reader, writer, **kwargs):
                        try:
                            writer.write(b'220 synthetic acceptance ready\r\n')
                            await writer.drain()
                            await reader.read()
                        finally:
                            writer.close()
                            await writer.wait_closed()
                            handled.set()

                    with patch.object(smtp, 'MAX_CONCURRENT_SESSIONS', 1 if limit == 'global' else 10), \
                            patch.object(smtp, 'MAX_SESSIONS_PER_IP', 1 if limit == 'per_ip' else 10), \
                            patch.object(smtp, '_handle', new_callable=AsyncMock, side_effect=handle) as handler, \
                            patch.object(smtp.asyncio, 'start_server', side_effect=start), \
                            patch.object(smtp.logger, 'info') as log, \
                            patch.dict(os.environ, {'SMTP_LISTEN_HOST': '127.0.0.1', 'SMTP_LISTEN_PORT': '0'}):
                        try:
                            if mode == 'legacy':
                                serving = asyncio.create_task(smtp._serve_legacy())
                            else:
                                coordinator = smtp.SmtpShutdownCoordinator()
                                await coordinator.start('127.0.0.1', 0)
                            await asyncio.wait_for(ready.wait(), 2)
                            accepted, writer = await asyncio.open_connection(*addresses[0])
                            writers.append(writer)
                            self.assertEqual(await asyncio.wait_for(accepted.readline(), 2),
                                             b'220 synthetic acceptance ready\r\n')
                            rejected, writer = await asyncio.open_connection(*addresses[0])
                            writers.append(writer)
                            expected = (b'421 SMTP service busy, try again later\r\n' if mode == 'legacy'
                                        else b'421 4.3.2 SMTP service unavailable, try again later\r\n')
                            self.assertEqual(await asyncio.wait_for(rejected.readline(), 2), expected)
                            self.assertEqual(await asyncio.wait_for(rejected.readline(), 2), b'')
                            handler.assert_awaited_once()
                            log.assert_any_call('Internet Mail (SMTP) listener on %s:%d', '127.0.0.1', 0)
                        finally:
                            for writer in writers:
                                writer.close()
                            await asyncio.gather(*(writer.wait_closed() for writer in writers),
                                                 return_exceptions=True)
                            if coordinator is not None:
                                await asyncio.wait_for(coordinator.finish(), 2)
                            if serving is not None:
                                serving.cancel()
                                await asyncio.gather(serving, return_exceptions=True)
                            if handler.await_count:
                                await asyncio.wait_for(handled.wait(), 2)
