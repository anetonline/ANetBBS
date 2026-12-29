"""The event-loop stall monitor reports how long the terminal server was
blocked and which ANetBBS code was running, and stays quiet otherwise."""
import asyncio
import os
import time
import unittest
from unittest import mock

from anetbbs.core import loop_monitor
from anetbbs.core.loop_monitor import LoopStallMonitor


def _real_sleep(seconds):
    """time.sleep that really blocks, even if an earlier test imported
    anetbbs.web_app (eventlet.monkey_patch() makes time.sleep yield)."""
    import sys
    patcher = sys.modules.get('eventlet.patcher')
    if patcher is not None and patcher.is_monkey_patched('time'):
        return patcher.original('time').sleep(seconds)
    return time.sleep(seconds)


def blocking_database_call():
    _real_sleep(0.6)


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
                _real_sleep(0.02)
                await asyncio.sleep(0)
        mon, logged = self._run(body)
        self.assertEqual(mon.stalls, 0)
        self.assertEqual(logged, [])

    def test_repeated_stalls_are_rate_limited(self):
        async def body():
            for _ in range(3):
                _real_sleep(0.4)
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


    def test_still_works_after_eventlet_monkey_patching(self):
        """anetbbs.web_app calls eventlet.monkey_patch() on import; a test
        run (or any process) that imported it must not blind the monitor."""
        import subprocess
        import sys
        code = (
            "import eventlet; eventlet.monkey_patch()\n"
            "import asyncio, time\n"
            "from anetbbs.core.loop_monitor import LoopStallMonitor\n"
            "def blocking_database_call():\n"
            "    import eventlet.patcher as p\n"
            "    p.original('time').sleep(0.6)\n"
            "out = []\n"
            "async def main():\n"
            "    m = LoopStallMonitor(asyncio.get_running_loop(), threshold=0.25,\n"
            "                         log=lambda msg, *a: out.append(msg % a))\n"
            "    m.start(); await asyncio.sleep(0.3)\n"
            "    blocking_database_call(); await asyncio.sleep(0.4); m.stop()\n"
            "asyncio.run(main())\n"
            "print(out)\n")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        res = subprocess.run([sys.executable, '-c', code], capture_output=True,
                             text=True, timeout=60, cwd=root)
        self.assertEqual(res.returncode, 0, res.stderr[-2000:])
        self.assertIn('blocking_database_call', res.stdout)


if __name__ == '__main__':
    unittest.main()
