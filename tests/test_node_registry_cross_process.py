"""Node numbers, node chat and menu messages work across processes.

These used to live in one process's memory (multinode._NODES and
sysop_paging._inbox). The web admin's reply to a sysop page runs in the
web service, a different process from the callers' sessions, so the
reply never arrived. Terminal workers split callers over several
processes, so node numbers, chat and whispers have to be shared too.

"Another process" is simulated here by writing rows with a different
origin, or rows that have no NodeEntry in this process.
"""
import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod


class NodeRegistryCrossProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.node_registry_test.db')
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()
            ids = []
            for name in ('nralice', 'nrbob', 'nrcarol'):
                u = User(username=name, email=f'{name}@example.com', password_hash='x')
                db.session.add(u)
                db.session.flush()
                ids.append(u.id)
            db.session.commit()
        cls.alice_id, cls.bob_id, cls.carol_id = ids
        cls._patch = patch('anetbbs.features.bbs_ui._app', return_value=cls.app)
        cls._patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._patch.stop()
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)

    def setUp(self):
        from anetbbs.features import multinode, node_registry, sysop_paging
        from anetbbs.models import db, NodeActivity, NodeMessage
        multinode._NODES.clear()
        sysop_paging._inbox.clear()
        node_registry._poller.last_id = None
        with self.app.app_context():
            NodeActivity.query.delete()
            NodeMessage.query.delete()
            db.session.commit()

    def _user(self, uid, name):
        return {'id': uid, 'username': name}

    def _other_process_node(self, slot, uid, name, age_seconds=0):
        """A live node held by a session in some other process."""
        from anetbbs.models import db, NodeActivity
        with self.app.app_context():
            seen = datetime.utcnow() - timedelta(seconds=age_seconds)
            row = NodeActivity(slot=slot, user_id=uid, username=name,
                               protocol='ssh', peer='10.0.0.9',
                               started_at=seen, last_seen=seen)
            db.session.add(row)
            db.session.commit()
            return row.id

    def _other_process_message(self, **kw):
        from anetbbs.models import db, NodeMessage
        with self.app.app_context():
            db.session.add(NodeMessage(origin='elsewhere:1:x', **kw))
            db.session.commit()

    # -- node numbers -------------------------------------------------

    def test_node_numbers_are_unique_across_processes(self):
        from anetbbs.features import multinode
        self._other_process_node(1, self.bob_id, 'nrbob')
        entry = multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                       'telnet', '1.2.3.4', 4)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.slot, 2)        # 1 is taken elsewhere
        self.assertTrue(entry.node_activity_id)

    def test_a_crashed_process_node_is_taken_over(self):
        from anetbbs.features import multinode, node_registry
        self._other_process_node(1, self.bob_id, 'nrbob',
                                 age_seconds=node_registry.STALE_SECONDS + 30)
        entry = multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                       'telnet', '1.2.3.4', 1)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.slot, 1)

    def test_all_nodes_busy_across_processes(self):
        from anetbbs.features import multinode
        self._other_process_node(1, self.bob_id, 'nrbob')
        self._other_process_node(2, self.carol_id, 'nrcarol')
        self.assertIsNone(multinode.acquire_slot(
            self._user(self.alice_id, 'nralice'), 'telnet', '1.2.3.4', 2))

    def test_the_database_refuses_a_second_live_row_for_one_node(self):
        from anetbbs.models import db, NodeActivity
        from sqlalchemy.exc import IntegrityError
        self._other_process_node(3, self.bob_id, 'nrbob')
        with self.app.app_context():
            db.session.add(NodeActivity(slot=3, username='x', protocol='telnet'))
            with self.assertRaises(IntegrityError):
                db.session.commit()
            db.session.rollback()

    def test_node_list_shows_callers_in_other_processes(self):
        from anetbbs.features import multinode
        self._other_process_node(1, self.bob_id, 'nrbob')
        multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                               'telnet', '1.2.3.4', 4)
        names = [(n.slot, n.username) for n in multinode.list_nodes()]
        self.assertEqual(names, [(1, 'nrbob'), (2, 'nralice')])

    # -- chat and whispers ---------------------------------------------

    def test_chat_from_another_process_reaches_this_one(self):
        from anetbbs.features import multinode, node_registry
        entry = multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                       'telnet', '1.2.3.4', 4)
        node_registry._poller.poll_once()      # start point
        self._other_process_message(kind='msg', sender='nrbob', sender_slot=9,
                                    text='hello from another core')
        node_registry._poller.poll_once()
        msg = entry.queue.get_nowait()
        self.assertEqual((msg['kind'], msg['from'], msg['text']),
                         ('msg', 'nrbob', 'hello from another core'))

    def test_own_chat_lines_are_not_delivered_twice(self):
        from anetbbs.features import multinode, node_registry
        a = multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                   'telnet', '1.2.3.4', 4)
        b = multinode.acquire_slot(self._user(self.bob_id, 'nrbob'),
                                   'telnet', '1.2.3.5', 4)
        node_registry._poller.poll_once()
        multinode.broadcast('nralice', 'hi', kind='msg', sender_slot=a.slot)
        self.assertEqual(b.queue.qsize(), 1)   # delivered at once
        node_registry._poller.poll_once()
        self.assertEqual(b.queue.qsize(), 1)   # and not again by the poller
        self.assertEqual(a.queue.qsize(), 0)   # never to the sender

    def test_whisper_to_a_node_in_another_process(self):
        from anetbbs.features import multinode
        from anetbbs.models import NodeMessage
        self._other_process_node(5, self.bob_id, 'nrbob')
        self.assertTrue(multinode.whisper(5, 'nralice', 'psst'))
        with self.app.app_context():
            row = NodeMessage.query.filter_by(kind='whisper').one()
            self.assertEqual((row.target_slot, row.text), (5, 'psst'))
        self.assertFalse(multinode.whisper(6, 'nralice', 'nobody there'))

    def test_whisper_from_another_process_reaches_only_its_node(self):
        from anetbbs.features import multinode, node_registry
        a = multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                   'telnet', '1.2.3.4', 4)
        b = multinode.acquire_slot(self._user(self.bob_id, 'nrbob'),
                                   'telnet', '1.2.3.5', 4)
        node_registry._poller.poll_once()
        self._other_process_message(kind='whisper', sender='nrcarol',
                                    target_slot=b.slot, text='just you')
        node_registry._poller.poll_once()
        self.assertEqual(b.queue.get_nowait()['text'], 'just you')
        self.assertEqual(a.queue.qsize(), 0)

    # -- messages for the next menu (sysop page replies) -------------------

    def test_page_reply_sent_by_another_process_reaches_the_caller(self):
        """The web admin's Reply runs in the web service. It must reach a
        caller whose session runs in the terminal service."""
        from anetbbs.features import multinode, node_registry, sysop_paging
        multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                               'telnet', '1.2.3.4', 4)
        with self.app.test_request_context():
            sysop_paging.push_message(self.alice_id, 'SysOp', 'on my way')
        # Nothing may depend on the sender's memory: the web service
        # is a different process.
        sysop_paging._inbox.clear()
        node_registry._poller.poll_once()
        self.assertEqual(sysop_paging.pop_messages(self.alice_id),
                         [{'sender': 'SysOp', 'text': 'on my way'}])
        node_registry._poller.poll_once()      # delivered once only
        self.assertEqual(sysop_paging.pop_messages(self.alice_id), [])

    def test_page_reply_waits_for_an_offline_caller(self):
        from anetbbs.features import multinode, node_registry, sysop_paging
        with self.app.test_request_context():
            sysop_paging.push_message(self.carol_id, 'SysOp', 'call me')
        sysop_paging._inbox.clear()
        node_registry._poller.poll_once()      # carol not online yet
        multinode.acquire_slot(self._user(self.carol_id, 'nrcarol'),
                               'telnet', '1.2.3.6', 4)
        node_registry._poller.poll_once()
        self.assertEqual(sysop_paging.pop_messages(self.carol_id),
                         [{'sender': 'SysOp', 'text': 'call me'}])

    def test_page_reply_without_a_running_poller(self):
        from anetbbs.features import sysop_paging
        with self.app.test_request_context():
            sysop_paging.push_message(self.bob_id, 'SysOp', 'direct read')
        sysop_paging._inbox.clear()
        self.assertEqual(sysop_paging.pop_messages(self.bob_id),
                         [{'sender': 'SysOp', 'text': 'direct read'}])

    def test_the_poller_runs_on_the_terminal_loop(self):
        from anetbbs.features import multinode, node_registry

        async def main():
            multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                   'telnet', '1.2.3.4', 4)
            self.assertTrue(node_registry.poller_running())
            node_registry._poller.task.cancel()
        asyncio.run(main())

    def test_a_wake_up_delivers_without_waiting_for_the_poll(self):
        from anetbbs.features import multinode, node_registry

        async def main():
            entry = multinode.acquire_slot(self._user(self.alice_id, 'nralice'),
                                           'telnet', '1.2.3.4', 4)
            await asyncio.sleep(0.1)
            got = []
            for n in range(3):
                self._other_process_message(kind='msg', sender='nrbob',
                                            sender_slot=9, text=str(n))
                node_registry.wake()
                got.append((await asyncio.wait_for(entry.queue.get(), 5))['text'])
            node_registry._poller.task.cancel()
            return got
        with patch.object(node_registry, 'POLL_SECONDS', 60):
            self.assertEqual(asyncio.run(main()), ['0', '1', '2'])

    def test_posting_notifies_after_the_message_is_stored(self):
        from anetbbs.features import node_registry
        from anetbbs.models import NodeMessage
        seen = []

        def notified():
            with self.app.app_context():
                seen.append(NodeMessage.query.count())
            raise OSError('a failed wake-up must not lose the message')
        node_registry.set_notifier(notified)
        self.addCleanup(node_registry.set_notifier, None)
        node_registry.post('msg', 'hi', sender='nralice')
        self.assertEqual(seen, [1])


    # -- login limits shared by every process ----------------------------

    def test_login_attempts_counted_by_another_process_count_here(self):
        """Terminal callers from one address can be served by different
        worker processes; the auto-ban limit must count all of them."""
        from anetbbs.features import rate_limit
        from anetbbs.models import db, RateLimitHit
        key = 'terminal_login:203.0.113.9'
        with self.app.app_context():
            RateLimitHit.query.filter_by(key=key).delete()
            for _ in range(3):              # three tries in another worker
                db.session.add(RateLimitHit(key=key))
            db.session.commit()
        rate_limit._buckets.clear()         # this process saw none of them
        self.assertFalse(rate_limit.shared_check(key, 3, 300))

    def test_a_successful_login_refunds_only_its_own_attempt(self):
        from anetbbs.features import rate_limit
        from anetbbs.models import RateLimitHit
        key = 'terminal_login:203.0.113.10'
        self.assertTrue(rate_limit.shared_check(key, 3, 300))   # failure
        self.assertTrue(rate_limit.shared_check(key, 3, 300))   # success...
        rate_limit.shared_refund(key)                           # ...refunded
        with self.app.app_context():
            self.assertEqual(RateLimitHit.query.filter_by(key=key).count(), 1)


if __name__ == '__main__':
    unittest.main()
