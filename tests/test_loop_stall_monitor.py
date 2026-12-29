"""The event-loop stall monitor reports how long the terminal server was
blocked and which ANetBBS code was running, and stays quiet otherwise."""
import asyncio
import os
import time
import unittest
from unittest import mock

from anetbbs.core import loop_monitor
from anetbbs.core.loop_monitor import LoopStallMonitor


def blocking_database_call():
    time.sleep(0.6)


class LoopStallMonitorTests(unittest.TestCase):
    def _run(self, body, threshold=0.25):
        logged = []

        async def scenario():
            mon = LoopStallMonitor(asyncio.get_running_loop(), threshold=threshold,
                                   log=lambda msg, *a: logged.append(msg % a))
            self.assertTrue(mon.start())
            await asyncio.sleep(0.3)
            try:
                await body()
                await asyncio.sleep(0.4)
            finally:
                mon.stop()
            return mon
        return asyncio.run(scenario()), logged

    def test_blocking_call_is_reported_with_duration_and_location(self):
        async def body():
            blocking_database_call()
        mon, logged = self._run(body)
        self.assertEqual(mon.stalls, 1)
        self.assertEqual(len(logged), 1, logged)
        self.assertIn('unresponsive for 0.', logged[0])
        self.assertIn('blocking_database_call', logged[0])

    def test_library_frames_under_an_anetbbs_named_folder_are_not_ours(self):
        lib = '/opt/anetbbs/venv/lib/python3.13/site-packages/sqlalchemy/engine/base.py'
        ours = os.path.join(loop_monitor._PKG_DIR, 'features', 'bbs_ui.py')
        code = compile('def list_boards():\n    return f()\n', ours, 'exec')
        lib_code = compile('def f():\n    import sys\n    return sys._getframe()\n',
                           lib, 'exec')
        ns = {}
        exec(lib_code, ns)
        exec(code, ns)
        where = loop_monitor._where(ns['list_boards']())
        self.assertIn('list_boards', where)
        self.assertNotIn('site-packages', where)

    def test_busy_but_responsive_loop_is_not_reported(self):
        async def body():
            for _ in range(20):
                time.sleep(0.02)
                await asyncio.sleep(0)
        mon, logged = self._run(body)
        self.assertEqual(mon.stalls, 0)
        self.assertEqual(logged, [])

    def test_repeated_stalls_are_rate_limited(self):
        async def body():
            for _ in range(3):
                time.sleep(0.4)
                await asyncio.sleep(0.2)
        mon, logged = self._run(body)
        self.assertEqual(mon.stalls, 3)
        self.assertEqual(len(logged), 1, logged)

    def test_zero_threshold_turns_it_off(self):
        with mock.patch.dict(os.environ, {'LOOP_STALL_WARN_MS': '0'}):
            self.assertEqual(loop_monitor.threshold_from_env(), 0)
            mon = LoopStallMonitor(mock.Mock())
            self.assertFalse(mon.start())
        with mock.patch.dict(os.environ, {'LOOP_STALL_WARN_MS': 'junk'}):
            self.assertEqual(loop_monitor.threshold_from_env(), 0.5)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('LOOP_STALL_WARN_MS', None)
            self.assertEqual(loop_monitor.threshold_from_env(), 0.5)


if __name__ == '__main__':
    unittest.main()
