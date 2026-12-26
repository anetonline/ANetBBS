"""The ebook reader must not hang, or freeze other callers, when Gutendex
is slow or down.

Gutendex (the catalog API over Project Gutenberg) has been seen hanging
for 25 s and more per request while gutenberg.org itself answered in
under a second. On a live BBS that produced:

1. "Classics" looked up each of its nine books on Gutendex, one after
   another, before showing the list: minutes of "Loading classics...".
2. Opening a book depended on Gutendex for the text address, with no
   fallback, and the lookup URL lacked its trailing slash (a redirect
   first, so two slow requests).
3. Over telnet/SSH all of it ran on the event loop every session in the
   process shares: every other caller (MRC, SSH, telnet, PETSCII, new
   connections) froze while one waited.

Also covered: each redirect hop of a book download is validated and
pinned (curl's -L would skip that), two callers opening the same new
book download it once, and the reader's worker pool is bounded.

No network is used: every outside call is patched.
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
from sqlalchemy.exc import IntegrityError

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
    """EbookCache.query stand-in backed by the test's list of saved rows."""

    def __init__(self, store):
        self.store = store

    def filter_by(self, **kwargs):
        self.want = kwargs.get('source_id')
        return self

    def first(self):
        return next((r for r in self.store if r.source_id == self.want), None)


class _FetchCase(unittest.TestCase):
    """_fetch_and_cache_book with the database replaced by a list."""

    def setUp(self):
        self.store = []
        store = self.store

        class Row(SimpleNamespace):
            query = _FakeQuery(store)

        self.Row = Row
        self.commit_error = None

        def commit():
            if self.commit_error:
                err, self.commit_error = self.commit_error, None
                raise err

        def add(row):
            store.append(row)

        def rollback():
            self.rolled_back = True

        self.rolled_back = False
        fake_db = SimpleNamespace(session=SimpleNamespace(
            add=add, commit=commit, rollback=rollback))
        for p in (patch.object(ebooks, 'EbookCache', Row),
                  patch.object(ebooks, 'db', fake_db)):
            p.start()
            self.addCleanup(p.stop)


class FetchBookTests(_FetchCase):
    def test_gutendex_answering_normally(self):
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
        self.assertEqual((book.title, book.author, book.language),
                         ('Frankenstein', 'Shelley, Mary', 'en'))

    def test_gutendex_timing_out_falls_back_to_gutenbergs_own_address(self):
        with patch.object(ebooks.requests, 'get',
                          side_effect=requests.Timeout('read timed out')), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT) as curl:
            book = ebooks._fetch_and_cache_book('84')
        curl.assert_called_once_with(
            'https://www.gutenberg.org/ebooks/84.txt.utf-8')
        self.assertEqual(book.title, 'Frankenstein; or, The Modern Prometheus')
        self.assertEqual(book.author, 'Mary Wollstonecraft Shelley')
        self.assertIn('Letter one', book.content)
        self.assertEqual(self.store, [book])

    def test_gutendex_down_uses_the_callers_title_for_a_searched_book(self):
        with patch.object(ebooks.requests, 'get',
                          side_effect=requests.ConnectionError('down')), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT):
            book = ebooks._fetch_and_cache_book('4300', 'Ulysses', 'James Joyce')
        self.assertEqual((book.title, book.author), ('Ulysses', 'James Joyce'))

    def test_repeated_gutendex_failures_each_cost_one_short_lookup(self):
        timeouts = []

        def fake_get(url, params=None, timeout=None, headers=None):
            timeouts.append(timeout)
            raise requests.Timeout('read timed out')

        with patch.object(ebooks.requests, 'get', side_effect=fake_get), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT):
            for gid in ('84', '345', '11'):
                ebooks._fetch_and_cache_book(gid)
        self.assertEqual(len(timeouts), 3)
        self.assertTrue(all(t <= 10 for t in timeouts), timeouts)

    def test_a_cached_book_is_returned_without_any_network_call(self):
        row = self.Row(source_id='84', title='Cached')
        self.store.append(row)
        with patch.object(ebooks.requests, 'get', side_effect=_no_network), \
             patch.object(ebooks.subprocess, 'run', side_effect=_no_network):
            self.assertIs(ebooks._fetch_and_cache_book('84'), row)

    def test_an_id_that_is_not_a_number_is_refused_without_a_fetch(self):
        with patch.object(ebooks.requests, 'get', side_effect=_no_network), \
             patch.object(ebooks.subprocess, 'run', side_effect=_no_network):
            for bad in ('../1', '84?x=1', '', '84/', '\u00b2'):
                self.assertIsNone(ebooks._fetch_and_cache_book(bad), bad)

    def test_two_callers_opening_the_same_new_book_download_it_once(self):
        downloads = []

        def slow_curl(url):
            downloads.append(url)
            time.sleep(0.3)
            return _TEXT

        results = []
        with patch.object(ebooks.requests, 'get',
                          side_effect=requests.Timeout('x')), \
             patch.object(ebooks, '_curl_fetch_text', side_effect=slow_curl):
            threads = [threading.Thread(
                target=lambda: results.append(ebooks._fetch_and_cache_book('84')))
                for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        self.assertEqual(len(downloads), 1)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r is results[0] for r in results))
        self.assertEqual(ebooks._book_locks, {})

    def test_another_process_caching_it_first_is_not_an_error(self):
        other = self.Row(source_id='84', title='From the web service')

        def commit_race():
            self.store.clear()
            self.store.append(other)
            raise IntegrityError('insert', {}, Exception('UNIQUE constraint failed'))

        with patch.object(ebooks.requests, 'get',
                          side_effect=requests.Timeout('x')), \
             patch.object(ebooks, '_curl_fetch_text', return_value=_TEXT), \
             patch.object(ebooks.db.session, 'commit', side_effect=commit_race):
            book = ebooks._fetch_and_cache_book('84')
        self.assertIs(book, other)
        self.assertTrue(self.rolled_back)


def _curl_result(body, code=200, location=''):
    return SimpleNamespace(returncode=0, stderr=b'',
                           stdout=body + b'\n%d %s' % (code, location.encode()))


class RedirectTests(unittest.TestCase):
    """Gutenberg's standard address redirects to its cache file. Each hop
    is validated and pinned; curl itself never follows a redirect."""

    def _resolve(self, host, port, own_ports=None):
        if host == 'evil.example':
            return None, None, 'resolves to a private address'
        return 2, ({'www.gutenberg.org': '152.19.134.47'}.get(host, '93.184.216.34'),
                   port), None

    def test_a_redirect_is_followed_with_the_new_host_checked_and_pinned(self):
        runs = []

        def fake_run(args, **kw):
            runs.append(args)
            if len(runs) == 1:
                return _curl_result(b'', 302,
                                    'https://www.gutenberg.org/cache/epub/84/pg84.txt')
            return _curl_result(_TEXT.encode())

        with patch.object(ebooks, 'resolve_safe_destination', side_effect=self._resolve), \
             patch.object(ebooks.subprocess, 'run', side_effect=fake_run):
            text = ebooks._curl_fetch_text('https://www.gutenberg.org/ebooks/84.txt.utf-8')
        self.assertEqual(text, _TEXT)
        self.assertEqual(len(runs), 2)
        for args in runs:
            self.assertNotIn('-L', args)
            self.assertNotIn('-sL', args)
            self.assertEqual(args[-2], '--')
        self.assertEqual(runs[1][-1], 'https://www.gutenberg.org/cache/epub/84/pg84.txt')
        self.assertIn('www.gutenberg.org:443:152.19.134.47', runs[1])

    def test_a_redirect_to_a_private_address_is_refused_before_connecting(self):
        runs = []

        def fake_run(args, **kw):
            runs.append(args)
            return _curl_result(b'', 302, 'http://evil.example/internal')

        with patch.object(ebooks, 'resolve_safe_destination', side_effect=self._resolve), \
             patch.object(ebooks.subprocess, 'run', side_effect=fake_run):
            with self.assertRaises(requests.RequestException):
                ebooks._curl_fetch_text('https://www.gutenberg.org/ebooks/84.txt.utf-8')
        self.assertEqual(len(runs), 1)

    def test_a_redirect_to_another_scheme_is_refused(self):
        with patch.object(ebooks, 'resolve_safe_destination', side_effect=self._resolve), \
             patch.object(ebooks.subprocess, 'run',
                          return_value=_curl_result(b'', 302, 'file:///etc/passwd')) as run:
            with self.assertRaises(requests.RequestException):
                ebooks._curl_fetch_text('https://www.gutenberg.org/ebooks/84.txt.utf-8')
        self.assertEqual(run.call_count, 1)

    def test_a_redirect_loop_stops(self):
        with patch.object(ebooks, 'resolve_safe_destination', side_effect=self._resolve), \
             patch.object(ebooks.subprocess, 'run',
                          return_value=_curl_result(b'', 302, '/again')) as run:
            with self.assertRaises(requests.RequestException):
                ebooks._curl_fetch_text('https://www.gutenberg.org/ebooks/84.txt.utf-8')
        self.assertEqual(run.call_count, ebooks._MAX_REDIRECTS + 1)


class _Session:
    def __init__(self):
        self.user = {'id': 1}
        self.written = []

    async def write(self, text):
        self.written.append(text)

    async def read_line(self, prompt=''):
        return ''


class TerminalDoesNotFreezeOtherCallersTests(unittest.TestCase):
    """While an ebook operation waits, the event loop every other session
    shares keeps running: another coroutine (any other caller: MRC, SSH,
    telnet, PETSCII, a new connection, a WebSocket heartbeat) keeps
    ticking. Each of these fails against the original blocking code."""

    def setUp(self):
        from anetbbs.features import bbs_ui
        self.bbs_ui = bbs_ui
        fake_app = SimpleNamespace(app_context=contextlib.nullcontext)
        p = patch.object(bbs_ui, '_app', return_value=fake_app)
        p.start()
        self.addCleanup(p.stop)

    def _ui(self):
        return self.bbs_ui.BBSMenuUI(_Session())

    @staticmethod
    async def _ticking(work):
        """Run `work` while an 'other caller' timer ticks every 20 ms."""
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
            await asyncio.wait_for(work, timeout=15)
        finally:
            done.set()
            await other
        return ticks

    def test_opening_a_book_waits_in_a_worker_thread(self):
        ui = self._ui()
        where = {}

        def slow_fetch(source_id, title=None, author=None):
            where['thread'] = threading.current_thread().name
            time.sleep(0.5)
            return None     # "no readable text": ends the read quickly

        with patch.object(ebooks, '_fetch_and_cache_book', side_effect=slow_fetch):
            ticks = asyncio.run(self._ticking(
                ui._ebook_open_and_read('84', 'Frankenstein', 'Shelley')))
        self.assertTrue(where['thread'].startswith('ebook'), where)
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
            ticks = asyncio.run(self._ticking(ui._ebook_search()))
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

    def test_many_readers_at_once_stay_within_the_pool_and_others_keep_running(self):
        running, peak = 0, 0
        guard = threading.Lock()

        def slow_fetch(source_id, title=None, author=None):
            nonlocal running, peak
            with guard:
                running += 1
                peak = max(peak, running)
            time.sleep(0.2)
            with guard:
                running -= 1
            return None

        readers = [self._ui() for _ in range(10)]

        async def all_readers():
            await asyncio.gather(*(r._ebook_open_and_read(str(i)) for i, r
                                   in enumerate(readers)))

        with patch.object(ebooks, '_fetch_and_cache_book', side_effect=slow_fetch):
            ticks = asyncio.run(self._ticking(all_readers()))
        self.assertLessEqual(peak, self.bbs_ui._EBOOK_WORKERS)
        self.assertGreaterEqual(peak, 2)
        self.assertGreaterEqual(ticks, 10)
        for r in readers:
            self.assertIn('No readable text', ''.join(r.session.written))

    def test_a_caller_hanging_up_mid_fetch_leaves_the_others_running(self):
        started = threading.Event()

        def slow_fetch(source_id, title=None, author=None):
            started.set()
            time.sleep(0.4)
            return None

        ui = self._ui()

        async def hang_up():
            task = asyncio.create_task(ui._ebook_open_and_read('84'))
            while not started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()       # what a dropped connection does
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self.assertTrue(task.cancelled())
            await asyncio.sleep(0.4)    # others keep running meanwhile

        with patch.object(ebooks, '_fetch_and_cache_book', side_effect=slow_fetch):
            ticks = asyncio.run(self._ticking(hang_up()))
        self.assertGreaterEqual(ticks, 15)
        self.assertNotIn('No readable text', ''.join(ui.session.written))

    def test_a_hung_up_caller_still_waiting_for_a_worker_never_starts_a_download(self):
        release = threading.Event()
        fetched = []

        def blocking_fetch(source_id, title=None, author=None):
            fetched.append(source_id)
            release.wait(5)
            return None

        workers = self.bbs_ui._EBOOK_WORKERS
        busy = [self._ui() for _ in range(workers)]
        late = self._ui()

        async def run():
            tasks = [asyncio.create_task(r._ebook_open_and_read(str(i)))
                     for i, r in enumerate(busy)]
            while len(fetched) < workers:
                await asyncio.sleep(0.01)
            queued = asyncio.create_task(late._ebook_open_and_read('999'))
            await asyncio.sleep(0.05)
            queued.cancel()     # hangs up while every worker is busy
            with contextlib.suppress(asyncio.CancelledError):
                await queued
            release.set()
            await asyncio.gather(*tasks)
            await asyncio.sleep(0.1)

        with patch.object(ebooks, '_fetch_and_cache_book', side_effect=blocking_fetch):
            asyncio.run(run())
        self.assertNotIn('999', fetched)
        self.assertEqual(len(fetched), workers)

if __name__ == '__main__':
    unittest.main()
