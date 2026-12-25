"""The ebook reader must not hang, or freeze other callers, when Gutendex
is slow.

Gutendex (the catalog API over Project Gutenberg) has been seen hanging
for 25 s and more per request while gutenberg.org itself answered in
under a second. Three problems followed:

1. "Classics" looked up each of its nine books on Gutendex, one after
   another, before showing the list: minutes of "Loading classics...".
2. Opening a book depended on Gutendex for the text address, with no
   fallback, and the lookup URL lacked its trailing slash (a redirect
   first, so two slow requests).
3. Over telnet/SSH all of it ran on the event loop that every session
   in the process shares, so every other caller froze while one waited.

No network is used here: every outside call is patched.
"""
import asyncio
import contextlib
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests

import anetbbs.web.ebooks as ebooks

_TEXT = (
    "*** START OF THE PROJECT GUTENBERG EBOOK FRANKENSTEIN ***\n\n"
    + ("Letter one, a long body of text for the only chapter here. " * 30)
    + "\n\n*** END OF THE PROJECT GUTENBERG EBOOK FRANKENSTEIN ***\n")


def _no_network(*args, **kwargs):
    raise AssertionError('network call made: %r %r' % (args, kwargs))


class ClassicsShelfTests(unittest.TestCase):
    def test_shelf_is_shown_without_any_network_call(self):
        # Counted, not just raised: the old code caught any error from a
        # lookup and fell back quietly, so only the call count shows it.
        with patch.object(ebooks.requests, 'get', side_effect=_no_network) as get, \
             patch.object(ebooks.subprocess, 'run', side_effect=_no_network) as run:
            rows = ebooks.get_classics_list()
        self.assertEqual((get.call_count, run.call_count), (0, 0))
        self.assertEqual(len(rows), len(ebooks.CLASSIC_GUTENBERG_IDS))
        self.assertEqual(rows[1], {'source': 'gutenberg', 'source_id': '84',
                                   'title': 'Frankenstein; or, The Modern Prometheus',
                                   'author': 'Mary Wollstonecraft Shelley'})


class _FakeQuery:
    def filter_by(self, **kwargs):
        return self

    def first(self):
        return None


class _FakeCacheRow(SimpleNamespace):
    query = _FakeQuery()


class FetchBookTests(unittest.TestCase):
    def setUp(self):
        self.added = []
        fake_db = SimpleNamespace(session=SimpleNamespace(
            add=self.added.append, commit=lambda: None))
        for p in (patch.object(ebooks, 'EbookCache', _FakeCacheRow),
                  patch.object(ebooks, 'db', fake_db)):
            p.start()
            self.addCleanup(p.stop)

    def test_metadata_lookup_has_trailing_slash_and_short_timeout(self):
        seen = {}

        def fake_get(url, params=None, timeout=None, headers=None):
            seen['url'], seen['timeout'] = url, timeout
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
                'title': 'Frankenstein', 'authors': [{'name': 'Shelley, Mary'}],
                'languages': ['en'],
                'formats': {'text/plain; charset=utf-8': 'https://www.gutenberg.org/x.txt'}})

        with patch.object(ebooks.requests, 'get', side_effect=fake_get), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT) as curl:
            book = ebooks._fetch_and_cache_book('84')
        self.assertEqual(seen['url'], 'https://gutendex.com/books/84/')
        self.assertLessEqual(seen['timeout'], 10)
        curl.assert_called_once_with('https://www.gutenberg.org/x.txt')
        self.assertEqual(book.title, 'Frankenstein')

    def test_slow_gutendex_falls_back_to_gutenbergs_own_address(self):
        with patch.object(ebooks.requests, 'get',
                          side_effect=requests.Timeout('read timed out')), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT) as curl:
            book = ebooks._fetch_and_cache_book('84')
        curl.assert_called_once_with(
            'https://www.gutenberg.org/ebooks/84.txt.utf-8')
        self.assertEqual(book.title, 'Frankenstein; or, The Modern Prometheus')
        self.assertEqual(book.author, 'Mary Wollstonecraft Shelley')
        self.assertIn('Letter one', book.content)
        self.assertEqual(self.added, [book])

    def test_fallback_uses_the_callers_title_for_a_searched_book(self):
        with patch.object(ebooks.requests, 'get',
                          side_effect=requests.ConnectionError('down')), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT):
            book = ebooks._fetch_and_cache_book('4300', 'Ulysses', 'James Joyce')
        self.assertEqual((book.title, book.author), ('Ulysses', 'James Joyce'))

    def test_an_id_that_is_not_a_number_is_refused_without_a_fetch(self):
        with patch.object(ebooks.requests, 'get', side_effect=_no_network), \
             patch.object(ebooks.subprocess, 'run', side_effect=_no_network):
            for bad in ('../1', '84?x=1', '', '84/', '\u00b2'):
                self.assertIsNone(ebooks._fetch_and_cache_book(bad), bad)


class _Session:
    def __init__(self):
        self.user = {'id': 1}
        self.written = []

    async def write(self, text):
        self.written.append(text)

    async def read_line(self, prompt=''):
        return ''


class TerminalDoesNotFreezeOtherCallersTests(unittest.TestCase):
    """A slow fetch must run off the event loop: another coroutine (any
    other caller's session) keeps running while it waits."""

    def _ticks_during(self, coro_factory):
        async def run():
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
                await asyncio.wait_for(coro_factory(), timeout=10)
            finally:
                done.set()
                await other
            return ticks
        return asyncio.run(run())

    def _ui(self):
        from anetbbs.features import bbs_ui
        fake_app = SimpleNamespace(app_context=contextlib.nullcontext)
        p = patch.object(bbs_ui, '_app', return_value=fake_app)
        p.start()
        self.addCleanup(p.stop)
        return bbs_ui.BBSMenuUI(_Session())

    def test_opening_a_book_waits_in_a_worker_thread(self):
        ui = self._ui()
        loop_thread = threading.get_ident()
        where = {}

        def slow_fetch(source_id, title=None, author=None):
            where['thread'] = threading.get_ident()
            time.sleep(0.5)
            return None     # "no readable text": ends the read quickly

        with patch.object(ebooks, '_fetch_and_cache_book', side_effect=slow_fetch):
            ticks = self._ticks_during(
                lambda: ui._ebook_open_and_read('84', 'Frankenstein', 'Shelley'))
        self.assertNotEqual(where['thread'], loop_thread)
        self.assertGreaterEqual(ticks, 10, 'other callers froze during the fetch')
        self.assertIn('No readable text', ''.join(ui.session.written))

    def test_searching_waits_in_a_worker_thread(self):
        ui = self._ui()
        ui.session.read_line = AsyncMock(return_value='frankenstein')
        ui._ebook_pick_from_list = AsyncMock(return_value=None)

        def slow_search(query):
            time.sleep(0.5)
            return []

        with patch.object(ebooks, 'search_books', side_effect=slow_search):
            ticks = self._ticks_during(ui._ebook_search)
        self.assertGreaterEqual(ticks, 10, 'other callers froze during the search')

    def test_classics_list_appears_without_any_network_call(self):
        ui = self._ui()
        ui._ebook_pick_from_list = AsyncMock(return_value=None)
        with patch.object(ebooks.requests, 'get', side_effect=_no_network) as get, \
             patch.object(ebooks.subprocess, 'run', side_effect=_no_network) as run:
            asyncio.run(ui._ebook_classics())
        self.assertEqual((get.call_count, run.call_count), (0, 0))
        rows = ui._ebook_pick_from_list.call_args[0][1]
        self.assertEqual(len(rows), len(ebooks.CLASSIC_GUTENBERG_IDS))


if __name__ == '__main__':
    unittest.main()
