"""Terminal (ANSI/PETSCII) file lists read the same local listing snapshot
as the web file pages, instead of rescanning the area's storage (often a
NAS) on every redraw."""
import time
from unittest.mock import patch

from tests.test_file_upload_moderation import app, lab, native_event, wait_cache  # noqa: F401


def _listing(lab, user_id, **kwargs):  # noqa: F811
    from anetbbs.web.file_areas import terminal_area_listing
    with lab.app.app_context():
        return terminal_area_listing(lab.area_id, {'id': user_id}, **kwargs)


def test_first_visit_waits_for_background_scan_then_reuses_snapshot(lab):  # noqa: F811
    from anetbbs.web import file_areas as views
    (lab.storage / 'one.zip').write_bytes(b'x' * 10)
    (lab.storage / 'two.txt').write_bytes(b'y' * 20)
    rows = _listing(lab, lab.author_id)
    assert sorted((r['name'], r['size']) for r in rows) == [('one.zip', 10), ('two.txt', 20)]
    cache, _key = lab.cache_and_key()
    wait_cache(cache)
    # Fresh snapshot: listing again (every terminal redraw) must not scan.
    with patch.object(views, '_scan_area', side_effect=AssertionError('NAS scanned')):
        for _ in range(3):
            assert len(_listing(lab, lab.author_id)) == 2


def test_stale_snapshot_is_shown_at_once_while_refresh_runs(lab):  # noqa: F811
    from anetbbs.web import file_areas as views
    (lab.storage / 'old.txt').write_bytes(b'old')
    assert [r['name'] for r in _listing(lab, lab.author_id)] == ['old.txt']
    cache, key = lab.cache_and_key()
    wait_cache(cache)
    (lab.storage / 'new.txt').write_bytes(b'new')
    cache.invalidate(key)
    release = native_event()
    original = views._scan_area

    def slow_nas(*args, **kwargs):
        release.wait(10)
        return original(*args, **kwargs)

    try:
        with patch.object(views, '_scan_area', side_effect=slow_nas):
            started = time.monotonic()
            rows = _listing(lab, lab.author_id)
            assert time.monotonic() - started < 8  # the held NAS read waits 10 s
            assert [r['name'] for r in rows] == ['old.txt']
            release.set()
            wait_cache(cache)
    finally:
        release.set()
    assert sorted(r['name'] for r in _listing(lab, lab.author_id)) == ['new.txt', 'old.txt']


def test_unready_listing_falls_back_after_wait(lab):  # noqa: F811
    from anetbbs.web import file_areas as views
    release = native_event()

    def slow_nas(*args, **kwargs):
        release.wait(10)
        return []

    with patch.object(views, '_scan_area', side_effect=slow_nas):
        try:
            assert _listing(lab, lab.author_id, wait=0.3, poll=0.05) is None
        finally:
            release.set()
            wait_cache(lab.cache_and_key()[0])


def test_reader_without_access_gets_empty_list_not_fallback(lab):  # noqa: F811
    from anetbbs.models import db, FileArea
    (lab.storage / 'secret.txt').write_bytes(b'secret')
    with lab.app.app_context():
        db.session.get(FileArea, lab.area_id).is_sysop_only = True
        db.session.commit()
    assert _listing(lab, lab.author_id) == []
    assert [r['name'] for r in _listing(lab, lab.sysop_id)] == ['secret.txt']


def test_terminal_browser_redraws_do_not_rescan_storage(lab):  # noqa: F811
    import asyncio
    from anetbbs.features.bbs_ui import BBSMenuUI
    from anetbbs.web import file_areas as views
    from tests.test_file_upload_moderation import TerminalSession
    (lab.storage / 'a.zip').write_bytes(b'a')
    (lab.storage / 'b.zip').write_bytes(b'b')
    _listing(lab, lab.author_id)
    wait_cache(lab.cache_and_key()[0])
    ui = object.__new__(BBSMenuUI)
    ui.session = TerminalSession(lab.author_id)
    shown = []
    presses = iter([('key', ' ', 0), ('key', ' ', 0), ('key', ' ', 1), ('quit',)])

    async def lightbar(rows, *args, **kwargs):
        shown.append(sorted(r['name'] for r in rows))
        return next(presses)

    ui._rss_lightbar = lightbar
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch.object(views, '_scan_area', wraps=views._scan_area) as scans:
        asyncio.run(ui._file_area_browse(lab.area_id, 'Area', 'area', False, '', 'http://web',
                                         [], storage_path=str(lab.storage)))
    assert shown == [['a.zip', 'b.zip']] * 4
    assert scans.call_count == 0


def test_terminal_list_credits_the_real_source(lab):  # noqa: F811
    """A caller's own terminal upload showed 'FidoNet' as its source: the
    disk listing guessed FidoNet for any file with a description. It now
    shows the uploader, or a file echo's origin, as the database path does."""
    import asyncio
    from anetbbs.features.bbs_ui import BBSMenuUI
    from anetbbs.models import db, FileUpload, TicFile, User
    from tests.test_file_upload_moderation import TerminalSession
    for name in ('mine.zip', 'echo.zip', 'copied.zip'):
        (lab.storage / name).write_bytes(name.encode())
    with lab.app.app_context():
        author = db.session.get(User, lab.author_id).username
        db.session.add(FileUpload(uploader_id=lab.author_id, filename='mine.zip',
                                  original_filename='mine.zip', description='my upload',
                                  file_path=str(lab.storage / 'mine.zip'),
                                  file_area_id=lab.area_id))
        db.session.add(TicFile(filename='echo.zip', origin='21:1/100', status='filed',
                               file_area_id=lab.area_id, description='from the echo'))
        db.session.commit()
    _listing(lab, lab.author_id)
    wait_cache(lab.cache_and_key()[0])
    ui = object.__new__(BBSMenuUI)
    ui.session = TerminalSession(lab.author_id)
    seen = {}

    async def lightbar(rows, *args, **kwargs):
        seen.update({r['name']: r['who'] for r in rows})
        return ('quit',)

    ui._rss_lightbar = lightbar
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app):
        asyncio.run(ui._file_area_browse(lab.area_id, 'Area', 'area', False, '', 'http://web',
                                         [], storage_path=str(lab.storage)))
    assert seen == {'mine.zip': author, 'echo.zip': '21:1/100', 'copied.zip': 'sysop'}
