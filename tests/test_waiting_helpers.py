"""tests/waiting.py: returns as soon as the condition holds, fails clearly at the ceiling."""
import asyncio
import threading
import time
import unittest

from tests.waiting import async_wait_until, wait_until


class WaitingHelperTests(unittest.TestCase):
    def test_returns_the_true_value_as_soon_as_it_appears(self):
        box = []
        threading.Timer(0.05, box.append, ['ready']).start()
        self.assertEqual(wait_until(lambda: box and box[0]), 'ready')

    def test_fails_with_the_description_at_the_ceiling(self):
        start = time.monotonic()
        with self.assertRaisesRegex(AssertionError, 'never ready did not happen within 0.1 s'):
            wait_until(lambda: False, timeout=0.1, what='never ready')
        self.assertGreaterEqual(time.monotonic() - start, 0.1)

    def test_async_version_lets_other_tasks_run_while_waiting(self):
        async def scenario():
            box = []

            async def later():
                await asyncio.sleep(0.05)
                box.append(1)
            task = asyncio.create_task(later())
            await async_wait_until(lambda: box, what='other task')
            await task
            with self.assertRaisesRegex(AssertionError, 'nothing did not happen'):
                await async_wait_until(lambda: False, timeout=0.05, what='nothing')
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
