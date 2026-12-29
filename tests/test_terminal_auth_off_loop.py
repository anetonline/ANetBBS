"""Terminal password checks run off the event loop, a few at a time.

A check takes about half a second on a Raspberry Pi 3. On the loop it
froze every other caller; a login rush stacked up until SSH handshakes
timed out. scrypt needs about 32 MB per check, so at most one per CPU
core (up to 4) runs at once.
"""
import asyncio
import threading
import time
import unittest
from unittest import mock

from anetbbs.core import session as session_mod
from anetbbs.core.session import BBSSession


def _bare(um):
    s = BBSSession.__new__(BBSSession)
    s.user_manager = um
    s._client_ip = lambda: '192.0.2.9'
    return s


class AuthOffLoopTests(unittest.TestCase):
    def test_other_callers_keep_running_during_a_slow_check(self):
        um = mock.Mock()

        def slow_auth(username, password, ip=None):
            time.sleep(0.5)
            return {'id': 1, 'username': username}
        um.authenticate.side_effect = slow_auth

        async def scenario():
            ticks = []

            async def other_caller():
                for _ in range(10):
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.02)
            other = asyncio.create_task(other_caller())
            await asyncio.sleep(0.05)       # the other caller is mid-way
            result = await _bare(um)._authenticate('alice', 'pw')
            await other
            return result, ticks
        result, ticks = asyncio.run(scenario())
        self.assertEqual(result['username'], 'alice')
        um.authenticate.assert_called_once_with('alice', 'pw', ip='192.0.2.9')
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        self.assertLess(max(gaps), 0.25, 'the loop froze during the check')

    def test_concurrent_checks_are_capped(self):
        um = mock.Mock()
        lock = threading.Lock()
        state = {'now': 0, 'peak': 0}

        def auth(username, password, ip=None):
            with lock:
                state['now'] += 1
                state['peak'] = max(state['peak'], state['now'])
            time.sleep(0.05)
            with lock:
                state['now'] -= 1
            return None
        um.authenticate.side_effect = auth

        async def scenario():
            await asyncio.gather(*(_bare(um)._authenticate(f'u{i}', 'pw')
                                   for i in range(20)))
        with mock.patch.object(session_mod.os, 'cpu_count', return_value=2):
            asyncio.run(scenario())
        self.assertEqual(um.authenticate.call_count, 20)
        self.assertLessEqual(state['peak'], 2)


if __name__ == '__main__':
    unittest.main()
