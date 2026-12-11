"""Regression test for a real live bug: a message composed through the
web UI with genuine Unicode box-drawing characters (pasted CP437 art)
displayed correctly on the web, but showed as a wall of '?' when read
via a telnet/SSH terminal client (ANView, features/anedit.py).

Root cause: render_message_body_lines() used the same unconditional
`body.encode('latin-1', errors='replace')` bug as web/render_msg.py's
now-fixed _decode_charset() -- a genuine Unicode character (codepoint
above 0xFF, which real latin-1-wrapped bytes could never produce) is
lossy to encode as latin-1 and got silently replaced with '?'.
"""
import sys
import re
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.features.anedit import render_message_body_lines


def test_genuine_unicode_box_drawing_survives_terminal_render():
    body = '╔══╗\r\nHello\r\n╚══╝'
    lines = render_message_body_lines(body)
    joined = '\n'.join(lines)
    assert '?' not in joined
    assert '╔' in joined and '╗' in joined and '╚' in joined
    assert 'Hello' in joined


def test_real_cp437_bytes_still_translate_correctly():
    raw_bytes = bytes([0xC9, 0xCD, 0xCD, 0xBB])
    latin1_wrapped = raw_bytes.decode('latin-1')
    lines = render_message_body_lines(latin1_wrapped)
    joined = '\n'.join(lines)
    assert '╔══╗'[:1] in joined  # at least the corner survived
    assert '?' not in joined


def test_plain_ascii_body_unaffected():
    lines = render_message_body_lines('Hello, world!')
    assert any('Hello, world!' in l for l in lines)


def _visible(lines):
    return re.sub(r'\x1b\[[0-9;]*m', '', '\n'.join(lines))


@pytest.mark.parametrize('body', [
    'España: ¿Qué tal? Conexión, niño y pingüino. ¡Sí!',
    'Acentos: áéíóúü ÁÉÍÓÚÜ ñÑ.',
])
def test_explicit_unicode_preserves_spanish_accents(body):
    assert body in _visible(render_message_body_lines(body, decode_cp437=False))


@pytest.mark.parametrize(('body', 'legacy_glyph'), [('é', 'Θ'), ('ñ', '±')])
def test_same_codepoint_requires_an_explicit_representation(body, legacy_glyph):
    assert body in _visible(render_message_body_lines(body, decode_cp437=False))
    assert legacy_glyph in _visible(render_message_body_lines(body))


def test_unicode_mode_keeps_pipe_codes_and_ansi_block_art():
    body = '|12╔══╗ café|07\r\n\x1b[32m█ niño\x1b[0m'
    lines = render_message_body_lines(body, decode_cp437=False)
    visible = _visible(lines)
    assert len(lines) == 2
    assert '╔══╗ café' in visible and '█ niño' in visible
    assert '|12' not in visible and '|07' not in visible
    assert any('\x1b[' in line for line in lines)


def test_default_preserves_raw_cp437_accents_and_box_drawing():
    text = 'Español: ¿Qué tal? Conexión, niño y pingüino. ╔══╗'
    stored = text.encode('cp437').decode('latin-1')
    assert text in _visible(render_message_body_lines(stored))
