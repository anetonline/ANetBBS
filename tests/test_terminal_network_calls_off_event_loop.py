"""Terminal screens that wait on the network do it off the event loop.

The telnet/SSH service runs every caller's session on one asyncio event
loop. A blocking network call made directly in an async handler freezes
all of them until it returns. Found alongside the ebook reader's Gutendex
freeze: an RSS article image (DNS lookup, a download of up to 6 s and an
img2sixel run of up to 10 s, per image) and the dial-out address lookup.
Each test runs the screen with a slow stand-in for the network while a
second coroutine ticks, as any other caller's session would; it fails
if the ticking stops.
"""
import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _Session:
    def __init__(self):
        self.user = {'id': 1}
        self.written = []
        self.term_mode = 'ansi'

    async def write(self, text):
        self.written.append(text)

    async def read_line(self, prompt=''):
        return ''


async def _ticking(work):
    ticks = 0
    done = asyncio.Event()

    async def other_caller():
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.02)

    other = asyncio.create_task(other_caller())
    await asyncio.sleep(0)
    try:
        result = await asyncio.wait_for(work, timeout=10)
    finally:
        done.set()
        await other
    return ticks, result


class RssImageTests(unittest.TestCase):
    def test_a_slow_image_does_not_freeze_other_callers(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        ui = BBSMenuUI(_Session())

        def slow_fetch(url, **kw):
            time.sleep(0.5)
            return b'\x89PNG fake', None

        with mock.patch('shutil.which', return_value='/usr/bin/img2sixel'), \
             mock.patch('anetbbs.core.net_safety.resolve_safe_destination',
                        return_value=(2, ('93.184.216.34', 443), None)), \
             mock.patch('anetbbs.core.net_safety.safe_http_fetch',
                        side_effect=slow_fetch), \
             mock.patch('subprocess.run', return_value=SimpleNamespace(
                 returncode=0, stdout=b'\x1bPq#0sixel\x1b\\')):
            ticks, shown = asyncio.run(_ticking(
                ui._rss_render_sixel('https://example.com/a.png')))
        self.assertTrue(shown)
        self.assertIn('\x1bPq#0sixel\x1b\\', ''.join(ui.session.written))
        self.assertGreaterEqual(ticks, 10, 'other callers froze during the image fetch')

    def test_a_failed_image_still_reports_false(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        ui = BBSMenuUI(_Session())
        with mock.patch('shutil.which', return_value='/usr/bin/img2sixel'), \
             mock.patch('anetbbs.core.net_safety.resolve_safe_destination',
                        return_value=(2, ('93.184.216.34', 443), None)), \
             mock.patch('anetbbs.core.net_safety.safe_http_fetch',
                        return_value=(None, 'HTTP 404')):
            _ticks, shown = asyncio.run(_ticking(
                ui._rss_render_sixel('https://example.com/a.png')))
        self.assertFalse(shown)
        self.assertEqual(ui.session.written, [])


class DialoutLookupTests(unittest.TestCase):
    def test_a_slow_dns_lookup_does_not_freeze_other_callers(self):
        from anetbbs.features.dialout import DialoutMenu
        menu = DialoutMenu(_Session())

        def slow_resolve(host, port, own_ports=None):
            time.sleep(0.5)
            return None, None, 'resolves to a private address'

        with mock.patch('anetbbs.core.net_safety.resolve_safe_destination',
                        side_effect=slow_resolve):
            ticks, _ = asyncio.run(_ticking(
                menu._connect('Test', 'bbs.example', 23, 'telnet')))
        self.assertIn('Connect failed', ''.join(menu.session.written))
        self.assertGreaterEqual(ticks, 10, 'other callers froze during the DNS lookup')


if __name__ == '__main__':
    unittest.main()
