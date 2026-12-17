# tests/conftest.py
"""
Shared pytest fixtures for the whole tests/ tree.

anetbbs/features/rate_limit.py's `_buckets` is a process-global,
in-memory sliding-window dict (by design -- see its own docstring:
"Single-process only"), never reset between test files. Any test that
POSTs to /auth/login (many do, across many different test files/
classes) shares ONE cumulative counter for the whole pytest process,
regardless of which test DB/app instance each test class uses. A full
`pytest tests/` run can then trip a REAL 429 partway through -- not a
bug in the app, but a real test-isolation gap: whichever test happens
to be the one that pushes the shared bucket over "10 attempts / 5 min"
fails with a 429 where it expected a 200, and WHICH test that is
depends on collection order/count, so it can pass locally and fail in
CI (or vice versa) for no code reason at all. Confirmed by reproducing
it directly: every individual test file passed in isolation, but a
full-suite run deterministically failed on the same handful of
files/tests until this fixture was added.

Autouse + function-scoped so it runs before/after every single test,
including unittest.TestCase-style tests (pytest applies autouse
fixtures to those too) -- the safest, simplest fix rather than trying
to track down and coordinate every individual test file that happens
to touch /auth/login.
"""
import pytest


@pytest.fixture(autouse=True)
def _reset_rate_limit_buckets():
    from anetbbs.features import rate_limit
    rate_limit._buckets.clear()
    yield
    rate_limit._buckets.clear()


@pytest.fixture
def native_asyncio_executor(monkeypatch):
    """Keep terminal worker threads native when the web app shares pytest."""
    from concurrent.futures import _base, thread
    from eventlet.patcher import original

    threading = original('threading')
    monkeypatch.setattr(thread, 'threading', threading)
    monkeypatch.setattr(thread, 'queue', original('queue'))
    monkeypatch.setattr(_base, 'threading', threading)


@pytest.fixture(scope='session')
def _pristine_testing_db_uri():
    """Captures TestingConfig.SQLALCHEMY_DATABASE_URI before any test
    class has had a chance to mutate it.

    Session scope means this fixture's setup runs before any narrower
    (module/class/function) fixture's setup for the very first test
    collected -- including unittest.TestCase's setUpClass, which pytest
    treats as its own class-scoped fixture -- so the value captured
    here is guaranteed to be the real, never-mutated default.
    """
    import anetbbs.config as cfg_mod
    return cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI


@pytest.fixture(autouse=True, scope='module')
def _restore_testing_db_uri_after_module(_pristine_testing_db_uri):
    """TestingConfig.SQLALCHEMY_DATABASE_URI is a shared, mutable class
    attribute. ~25 test files swap it for a temp-file path in
    setUpClass and restore it in tearDownClass -- a pattern that works
    in isolation but leaks the temp path into every later test file's
    default whenever a given file's tearDownClass forgets the restore
    step (or raises before reaching it). That leak is invisible running
    any single file alone and only shows up as a confusing failure deep
    into a full-suite run, in whichever later file's setUpClass happens
    to capture the already-poisoned value as "original".

    Module-scoped, NOT function-scoped: several call sites (e.g.
    features/bbs_ui.py's `_app()`) deliberately re-read
    TestingConfig.SQLALCHEMY_DATABASE_URI on every call and cache a
    Flask app keyed on its current value, precisely so a test file can
    repoint the DB URI once in setUpClass and have every test method in
    that class/module keep using it. A function-scoped reset defeated
    that -- confirmed by reproducing it directly: resetting between
    individual test methods within the same class made `_app()`'s cache
    key change mid-class, so it silently rebuilt a brand-new (tableless)
    in-memory db for the second test method onward ("no such table:
    users"), a regression across 40+ previously-passing tests. Module
    scope's teardown fires once, after the LAST test in a module
    finishes (confirmed empirically: it runs after that module's last
    class's tearDownClass, and before the next module's setUpClass) --
    late enough to never interfere with any class/module-internal
    reuse of the URI, but still early enough that a forgetful
    tearDownClass can never leak past its own file's test run. This
    does not affect already-created Flask apps either way -- resetting
    the class attribute doesn't touch an already-bound SQLAlchemy
    engine, only what a *later* create_app()/`_app()` call would read.
    """
    yield
    import anetbbs.config as cfg_mod
    cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = _pristine_testing_db_uri


# ---------------------------------------------------------------------------
# Repo runtime-path write guard (audit L-18).
#
# The test suite must never write into the source tree's runtime locations
# (data/, logs/, instance/, bbs.log*, .env*). A developer's checkout keeps real
# files there -- e.g. data/admin_password.txt, the dev database, the dev
# log -- and a test that falls back to the repo default silently overwrites
# them. Snapshot (path, mtime, size) for those locations when the session
# starts, compare when it ends, and fail the run if anything changed.
# ---------------------------------------------------------------------------
import os as _os
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
_GUARDED_DIRS = ('data', 'logs', 'instance')


def _runtime_snapshot():
    snap = {}
    for name in _GUARDED_DIRS:
        root = _REPO_ROOT / name
        if not root.exists():
            continue
        # Directories carry their mtime, so a file created and deleted
        # again within the run (no trace left at the end) still shows.
        def _dmt(p):
            try:
                return ('dir', _os.lstat(p).st_mtime_ns)
            except OSError:
                return ('dir',)
        snap[str(root)] = _dmt(root)
        for dirpath, dirnames, filenames in _os.walk(root):
            dirnames[:] = [d for d in dirnames if d != '__pycache__']
            for d in dirnames:
                snap[_os.path.join(dirpath, d)] = _dmt(_os.path.join(dirpath, d))
            for fn in filenames:
                p = _os.path.join(dirpath, fn)
                try:
                    st = _os.lstat(p)
                except OSError:
                    continue
                snap[p] = (st.st_mtime_ns, st.st_size)
    # .env too: settings-page tests used to write the checkout's own .env.
    env_files = [p for p in _REPO_ROOT.glob('.env*') if not p.name.endswith('.example')]
    for p in list(_REPO_ROOT.glob('bbs.log*')) + env_files:
        try:
            st = _os.lstat(p)
        except OSError:
            continue
        snap[str(p)] = (st.st_mtime_ns, st.st_size)
    return snap


# Runtime path attributes defined on the base Config. TestingConfig already
# points them at a temp dir; tests that build a "development"/"production"
# app would otherwise inherit the source-tree defaults.
_RUNTIME_PATH_KEYS = ('DATA_DIR', 'LOG_FILE', 'DOWNLOADS_DIR', 'FILE_BULLETINS_DIR',
                      'ANSI_EDITOR_BROWSE_DIRS', 'TDF_FONTS_DIR', 'UPLOADS_DIR',
                      'AVATARS_DIR', 'NETWORK_JOIN_DIR', 'GAMES_DATA_DIR',
                      'ECHOMAIL_DATA_DIR',
                      # Tests that switch FLASK_ENV (e.g. to 'development' for a
                      # subprocess) still resolve install-root paths to scratch.
                      'INSTALL_DIR')


def _redirect_base_config_runtime_paths():
    import anetbbs.config as cfg_mod
    saved = {}
    for key in _RUNTIME_PATH_KEYS:
        saved[key] = cfg_mod.Config.__dict__.get(key)
        setattr(cfg_mod.Config, key, getattr(cfg_mod.TestingConfig, key))
    return saved


def _base_config_points_into_repo():
    import anetbbs.config as cfg_mod
    try:
        p = _Path(cfg_mod.Config.DATA_DIR).resolve()
    except (TypeError, OSError):
        return False
    return p == _REPO_ROOT or _REPO_ROOT in p.parents


# Game modules that keep save files at a module-level SAVE_DIR computed
# from the source tree (data/doors/<game>). Point them at scratch dirs for
# the session; tests that need their own dir still patch it themselves.
_MODULE_SAVE_DIRS = (
    ('anetbbs.features.darkforces_term', 'darkforces'),
    ('anetbbs.features.anetcraft', 'anetcraft'),
    ('anetbbs.features.mud.mp', 'mud'),
)


def _redirect_module_save_dirs():
    import importlib
    import anetbbs.config as cfg_mod
    root = _Path(cfg_mod.TestingConfig.DATA_DIR) / 'doors'
    for modname, sub in _MODULE_SAVE_DIRS:
        try:
            mod = importlib.import_module(modname)
        except Exception:
            continue
        setattr(mod, 'SAVE_DIR', root / sub)


def pytest_sessionstart(session):
    session.config._anetbbs_runtime_snapshot = _runtime_snapshot()
    _redirect_base_config_runtime_paths()
    _redirect_module_save_dirs()
    # BinkP falls back to a cwd-relative data/ when a test's app config
    # has no DATA_DIR; point its env override at the scratch tree.
    import anetbbs.config as cfg_mod
    _os.environ.setdefault('BINKP_INBOUND_DIR',
                           _os.path.join(cfg_mod.TestingConfig.DATA_DIR, 'binkp', 'inbound'))
    # anetbbs.main opens <source tree>/bbs.log when it is imported, unless
    # ANETBBS_LOG_FILE says otherwise; tests that import it must not create
    # that file (a fresh checkout, as in CI, tripped the guard below).
    _os.environ.setdefault('ANETBBS_LOG_FILE',
                           _os.path.join(cfg_mod.TestingConfig.DATA_DIR, 'bbs.log'))


@pytest.fixture(autouse=True)
def _keep_base_config_runtime_paths_out_of_repo():
    """Several tests importlib.reload(anetbbs.config), which rebuilds the
    base Config with source-tree defaults. Re-apply the redirect before
    and after every test so a reload can't leak into later tests."""
    if _base_config_points_into_repo():
        _redirect_base_config_runtime_paths()
    yield
    if _base_config_points_into_repo():
        _redirect_base_config_runtime_paths()


def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, '_anetbbs_runtime_snapshot', None)
    if before is None:
        return
    after = _runtime_snapshot()
    changed = sorted(p for p in set(before) | set(after)
                     if before.get(p) != after.get(p))
    if not changed:
        return
    rel = [_os.path.relpath(p, _REPO_ROOT) for p in changed]
    msg = ('Test run wrote into the source tree runtime paths '
           '(must use temporary directories instead):\n  '
           + '\n  '.join(rel[:50])
           + ('\n  ... and %d more' % (len(rel) - 50) if len(rel) > 50 else ''))
    reporter = session.config.pluginmanager.get_plugin('terminalreporter')
    if reporter is not None:
        reporter.write_sep('!', 'REPO RUNTIME WRITE GUARD')
        reporter.write_line(msg)
    else:
        print(msg)
    session.exitstatus = 1
