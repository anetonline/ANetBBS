"""Synchronet Ctrl-A colour codes (0x01 + one character) in file
descriptions are stripped. A FILE_ID.DIZ written on Synchronet carries
them; decoded as CP437 they stayed raw 0x01 bytes, which the web page
showed as glyphs ("<N", "<H") and a terminal as smileys. They are
removed when a description is extracted, and when one is listed, which
also covers descriptions cached or TIC-filed before this change."""
import json
import os
import types
import zipfile
from unittest import mock

from anetbbs.core.text_safety import strip_ctrla

DIZ = b'\x01H\x01CANSI ART PACK\x01N\r\n\x01KDecember \x01Y2026\x01N\r\n'
CLEAN = 'ANSI ART PACK\r\nDecember 2026'


def test_strip_ctrla():
    assert strip_ctrla('\x01HHello\x01N world') == 'Hello world'
    assert strip_ctrla('a\x01') == 'a'                    # lone code at the end
    assert strip_ctrla('x\x01\ny') == 'xy'                # code char may be anything
    assert strip_ctrla('|07pipe \x1b[1mansi') == '|07pipe \x1b[1mansi'   # left alone
    assert strip_ctrla('') == '' and strip_ctrla(None) is None


def test_extracted_diz_has_no_ctrla(tmp_path):
    from anetbbs.features.archive_meta import extract_archive_description
    z = tmp_path / 'art.zip'
    with zipfile.ZipFile(z, 'w') as zf:
        zf.writestr('FILE_ID.DIZ', DIZ)
    assert extract_archive_description(str(z)) == CLEAN


def test_listing_strips_cached_and_tic_descriptions(tmp_path):
    from anetbbs.web import file_areas
    for name in ('old.zip', 'tic.zip'):
        (tmp_path / name).write_bytes(b'x')
    st = os.stat(tmp_path / 'old.zip')
    # Cached before the fix: still has the codes.
    (tmp_path / '.descriptions.json').write_text(json.dumps({'old.zip': {
        'mtime': int(st.st_mtime), 'size': st.st_size,
        'description': DIZ.decode('cp437').rstrip()}}))
    tic = types.SimpleNamespace(filename='tic.zip', description='\x01GFrom a hub\x01N')
    query = mock.MagicMock()
    query.filter_by.return_value.all.return_value = [tic]
    area = types.SimpleNamespace(id=1, storage_path=str(tmp_path))
    from flask import Flask
    app = Flask(__name__)
    app.config['DATA_DIR'] = str(tmp_path / 'data')
    with app.app_context(), \
            mock.patch.object(file_areas, 'TicFile', mock.MagicMock(query=query)):
        rows = file_areas._scan_area_unlocked(area, extract_later=[])
    descs = {r['name']: r['description'] for r in rows}
    assert descs == {'old.zip': CLEAN, 'tic.zip': 'From a hub'}
