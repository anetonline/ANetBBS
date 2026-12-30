"""One shared spell-check dictionary per process.

pyspellchecker loads an English word list of about 11 MB. The message
editor's spell check (features/anedit.py) and message reflow
(web/render_msg.py) each used to load their own copy; they share this
one. Lazy, and None if the package is missing (both callers then skip
spell checking, as before).
"""
import threading

_lock = threading.Lock()
_checker = None
_tried = False


def get_spellchecker():
    global _checker, _tried
    if not _tried:
        with _lock:
            if not _tried:
                try:
                    from spellchecker import SpellChecker
                    _checker = SpellChecker()
                except ImportError:
                    _checker = None
                _tried = True
    return _checker
