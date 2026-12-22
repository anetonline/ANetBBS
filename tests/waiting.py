"""Wait for something to happen, instead of sleeping a fixed time.

GitHub's shared CI machines can pause a test process for a fraction of a
second at random. A test that sleeps a fixed time and then assumes something
has happened passes on a fast machine and fails there. Wait for the
condition itself, with a generous ceiling that only matters if the code is
really broken:

    from tests.waiting import wait_until, async_wait_until

    wait_until(lambda: server.ready, what='server ready')
    await async_wait_until(lambda: 'hello' in out, what='greeting')

To prove something happens BEFORE something else, check the order of the
two events (record both), not how many seconds the first one took.
"""
import asyncio
import time

CEILING = 15.0


def wait_until(predicate, timeout=CEILING, interval=0.01, what='condition'):
    """Return predicate()'s first true value; fail after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f'{what} did not happen within {timeout:g} s')
        time.sleep(interval)


async def async_wait_until(predicate, timeout=CEILING, interval=0.01, what='condition'):
    """The same, for asyncio tests: yields to the event loop while waiting."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if loop.time() >= deadline:
            raise AssertionError(f'{what} did not happen within {timeout:g} s')
        await asyncio.sleep(interval)
