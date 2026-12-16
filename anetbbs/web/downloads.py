"""Public downloads page — auto-listing for the sysop's release directory.

The sysop drops a file (release tarball, .iso, util, .sha256 sidecar)
into ``DOWNLOADS_DIR`` (default ``{INSTALL_DIR}/data/releases``) and it
shows up on ``/downloads/`` immediately. No DB rows, no manual link
plumbing — directory scan on every request, cached briefly so the
page is snappy.

Safety considerations:

* **Filename whitelist** by extension (configurable via
  ``DOWNLOADS_EXTENSIONS``). Defaults cover archives, ISOs, checksum
  sidecars, and the obvious BBS-era text drops.
* **Realpath check** before serving — both the resolved file path and
  the resolved directory path must share a common ancestor, so a
  symlink or ``../`` query string can't reach outside the configured
  directory.
* **No directory listing** — files only, depth 1. If the sysop drops
  a subdirectory it's invisible to the listing AND to the serve route.

The page is public by default (no login). Sysops who want to gate
downloads behind login can set ``DOWNLOADS_REQUIRE_LOGIN=true`` in
.env. Admin-only is one more env flip away if asked.
"""
import hashlib
import logging
import mimetypes
import os
import re
import threading
import time
from datetime import datetime

import requests

from flask import (Blueprint, abort, current_app, render_template,
                   send_from_directory)
from flask_login import current_user


logger = logging.getLogger(__name__)
downloads_bp = Blueprint('downloads', __name__, url_prefix='/downloads')


# Cheap thread-safe cache. Listing changes rarely — re-scan at most
# once every 5 s rather than on every request.
_LISTING_TTL_SEC = 5
_cache_lock = threading.Lock()
_cache: dict = {'ts': 0, 'dir': '', 'entries': []}

_NAME_RE = re.compile(r'^[A-Za-z0-9._+~\-]+$')


def _allowed_extensions(cfg):
    """Comma-separated extension list, normalised to lowercase + leading '.'."""
    raw = (cfg.get('DOWNLOADS_EXTENSIONS') or '').lower()
    exts = []
    for piece in raw.split(','):
        piece = piece.strip().lstrip('.')
        if piece:
            exts.append('.' + piece)
    return tuple(exts)


def _matches_extension(name: str, exts) -> bool:
    """Honor multi-segment extensions like ``.tar.gz`` — endswith() does
    the right thing here because we lowercased + dot-prefixed everything."""
    n = name.lower()
    return any(n.endswith(ext) for ext in exts)


# Checksum/signature sidecar extensions -- these describe another file
# in the listing, they aren't release artifacts of their own. Real bug
# found live: DOWNLOADS_EXTENSIONS' default whitelist includes these
# (so a generated .sha256 file is itself servable/downloadable, which
# is correct), but the directory scan below used to list them as their
# own top-level row too, WITH their own "generate SHA-256" shield
# button. Clicking that button on an already-generated
# `release.tar.gz.sha256` row hashed the sidecar file's own bytes and
# wrote `release.tar.gz.sha256.sha256` -- which then got listed as ITS
# OWN row with ITS OWN shield button, letting repeated clicks pile up
# an unbounded `.sha256.sha256.sha256...` chain (confirmed live: a real
# install accumulated 10 of these). Excluding sidecar extensions from
# the listing removes the row/button that starts the chain; see
# sha256_for()'s own matching guard below for defense in depth against
# a direct/typed URL doing the same thing.
_SIDECAR_EXTENSIONS = ('.sha256', '.md5', '.sig', '.asc')


def _is_sidecar_file(name: str) -> bool:
    n = name.lower()
    return any(n.endswith(ext) for ext in _SIDECAR_EXTENSIONS)


def _safe_filename(name: str) -> bool:
    return bool(_NAME_RE.match(name)) and '..' not in name


def _resolve_dir(cfg):
    """Return the absolute, real path of the downloads directory, or None
    if it's mis-configured. Creates it on first call so the page never
    404s on a fresh install."""
    d = cfg.get('DOWNLOADS_DIR') or ''
    if not d:
        return None
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as exc:
        logger.warning('downloads: cannot create %s: %s', d, exc)
        return None
    return os.path.realpath(d)


def _scan(cfg):
    """One directory scan. Returns a list of dicts sorted by mtime desc."""
    base = _resolve_dir(cfg)
    if not base or not os.path.isdir(base):
        return base, []
    exts = _allowed_extensions(cfg)
    out = []
    try:
        for name in os.listdir(base):
            if not _safe_filename(name):
                continue
            if not _matches_extension(name, exts):
                continue
            if _is_sidecar_file(name):
                continue
            full = os.path.join(base, name)
            if not os.path.isfile(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            from ..core.tz import fmt_eastern
            out.append({
                'name': name,
                'size': st.st_size,
                'mtime': st.st_mtime,
                'mtime_iso': fmt_eastern(
                    datetime.utcfromtimestamp(st.st_mtime), '%Y-%m-%d %H:%M %Z'),
                'mime': mimetypes.guess_type(name)[0] or 'application/octet-stream',
            })
    except OSError as exc:
        logger.warning('downloads: scan of %s failed: %s', base, exc)
        return base, []
    out.sort(key=lambda d: d['mtime'], reverse=True)
    return base, out


def _cached_scan(cfg):
    """Return (base_dir, entries) with a brief TTL cache so back-to-back
    page loads don't re-stat the directory every time."""
    base_hint = cfg.get('DOWNLOADS_DIR') or ''
    now = time.time()
    with _cache_lock:
        if (_cache['dir'] == base_hint
                and now - _cache['ts'] < _LISTING_TTL_SEC
                and _cache['entries'] is not None):
            return _cache.get('resolved_dir', base_hint), _cache['entries']

    base, entries = _scan(cfg)
    with _cache_lock:
        _cache['ts'] = now
        _cache['dir'] = base_hint
        _cache['resolved_dir'] = base
        _cache['entries'] = entries
    return base, entries


# GitHub releases (DOWNLOADS_GITHUB_REPO): asked at most once an hour
# (GitHub allows 60 unauthenticated API calls an hour per address), and
# a failure is remembered for 10 minutes so an outage isn't retried on
# every page view.
_GITHUB_TTL_SEC = 3600
_GITHUB_FAIL_TTL_SEC = 600
_GITHUB_SHOWN = 5
_github_lock = threading.Lock()
_github_cache: dict = {'ts': 0.0, 'repo': '', 'releases': [], 'ok': False}


def _github_release_rows(data):
    """Stable releases from GitHub's releases API, newest first, with
    only https links to github.com."""
    rows = []
    for rel in data if isinstance(data, list) else []:
        if not isinstance(rel, dict) or rel.get('draft') or rel.get('prerelease'):
            continue
        page = rel.get('html_url')
        if not (isinstance(page, str) and page.startswith('https://github.com/')):
            continue
        assets = []
        for a in rel.get('assets') or []:
            url = a.get('browser_download_url') if isinstance(a, dict) else None
            if isinstance(url, str) and url.startswith('https://github.com/'):
                size = a.get('size')
                assets.append({'name': str(a.get('name') or ''), 'url': url,
                               'size_h': _fmt_size(size if isinstance(size, int) else None)})
        rows.append({'tag': str(rel.get('tag_name') or ''),
                     'title': str(rel.get('name') or rel.get('tag_name') or ''),
                     'published': str(rel.get('published_at') or '')[:10],
                     'url': page, 'assets': assets})
        if len(rows) >= _GITHUB_SHOWN:
            break
    return rows


def _github_releases(cfg):
    """(repo, releases) for DOWNLOADS_GITHUB_REPO, or ('', []) when off."""
    from ..release_source import github_repo_ok
    repo = (cfg.get('DOWNLOADS_GITHUB_REPO') or '').strip()
    if not github_repo_ok(repo):
        return '', []
    now = time.time()
    with _github_lock:
        c = dict(_github_cache)
    ttl = _GITHUB_TTL_SEC if c['ok'] else _GITHUB_FAIL_TTL_SEC
    if c['repo'] == repo and now - c['ts'] < ttl:
        return repo, c['releases']
    releases, ok = c['releases'] if c['repo'] == repo else [], False
    try:
        resp = requests.get(f'https://api.github.com/repos/{repo}/releases',
                            params={'per_page': 20}, timeout=5,
                            headers={'User-Agent': 'ANetBBS/downloads',
                                     'Accept': 'application/vnd.github+json'})
        if resp.status_code == 200:
            releases, ok = _github_release_rows(resp.json()), True
        else:
            logger.warning('downloads: GitHub releases for %s: HTTP %s', repo, resp.status_code)
    except (requests.RequestException, ValueError) as exc:
        logger.warning('downloads: GitHub releases for %s: %s', repo, exc)
    with _github_lock:
        _github_cache.update({'ts': now, 'repo': repo, 'releases': releases, 'ok': ok})
    return repo, releases


def _fmt_size(n: int) -> str:
    if n is None:
        return '?'
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return f'{n:.1f} {unit}' if unit != 'B' else f'{n} {unit}'
        n /= 1024.0
    return f'{n:.1f} PB'


def _maybe_require_login(view):
    """Conditionally wrap the route — gate is controlled by config."""
    def wrapper(*args, **kwargs):
        cfg = current_app.config
        if cfg.get('DOWNLOADS_REQUIRE_LOGIN'):
            if not current_user.is_authenticated:
                from flask_login import login_required as _li
                return _li(view)(*args, **kwargs)
        return view(*args, **kwargs)
    wrapper.__name__ = view.__name__
    return wrapper


@downloads_bp.route('/')
@_maybe_require_login
def index():
    cfg = current_app.config
    if not cfg.get('DOWNLOADS_ENABLED', True):
        abort(404)
    base, entries = _cached_scan(cfg)
    # Pre-render display info to keep the template tidy.
    for e in entries:
        e['size_h'] = _fmt_size(e['size'])
    bbs_name = cfg.get('BBS_NAME', 'ANetBBS')
    github_repo, github_releases = _github_releases(cfg)
    return render_template('downloads/index.html',
                           entries=entries,
                           base_dir=base or cfg.get('DOWNLOADS_DIR'),
                           bbs_name=bbs_name,
                           github_repo=github_repo,
                           github_releases=github_releases)


@downloads_bp.route('/<path:filename>')
@_maybe_require_login
def serve(filename):
    """Serve one file. Filename is checked against the same whitelist
    the listing uses, and the resolved path is verified to be inside
    DOWNLOADS_DIR — symlinks or ``..`` traversal can't escape."""
    cfg = current_app.config
    if not cfg.get('DOWNLOADS_ENABLED', True):
        abort(404)
    if not _safe_filename(filename):
        abort(404)
    if not _matches_extension(filename, _allowed_extensions(cfg)):
        abort(404)
    base = _resolve_dir(cfg)
    if not base:
        abort(404)
    target = os.path.realpath(os.path.join(base, filename))
    if not target.startswith(base + os.sep) and target != base:
        abort(404)
    if not os.path.isfile(target):
        abort(404)
    return send_from_directory(base, filename, as_attachment=True)


@downloads_bp.route('/<filename>.sha256')
@_maybe_require_login
def sha256_for(filename):
    """Generate a SHA-256 on demand for a release file. Cached on disk
    next to the file so subsequent hits are free."""
    cfg = current_app.config
    if not cfg.get('DOWNLOADS_ENABLED', True):
        abort(404)
    if not _safe_filename(filename) or not _matches_extension(
            filename, _allowed_extensions(cfg)):
        abort(404)
    # Defense in depth against the sidecar-chaining bug fixed in
    # _scan() above (see _SIDECAR_EXTENSIONS' own comment) -- refuse to
    # generate a checksum of a checksum/signature file, regardless of
    # how this URL was reached (a stale bookmark, a typed URL), not
    # just when reached by clicking a listing row's own button.
    if _is_sidecar_file(filename):
        abort(404)
    base = _resolve_dir(cfg)
    if not base:
        abort(404)
    target = os.path.realpath(os.path.join(base, filename))
    if not target.startswith(base + os.sep):
        abort(404)
    if not os.path.isfile(target):
        abort(404)
    sidecar = target + '.sha256'
    if os.path.isfile(sidecar):
        try:
            with open(sidecar, 'r') as fh:
                return fh.read(), 200, {'Content-Type': 'text/plain'}
        except OSError:
            pass
    # Compute + cache
    h = hashlib.sha256()
    try:
        with open(target, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                h.update(chunk)
    except OSError:
        abort(500)
    digest = h.hexdigest()
    text = f'{digest}  {filename}\n'
    try:
        with open(sidecar, 'w') as fh:
            fh.write(text)
    except OSError:
        pass
    return text, 200, {'Content-Type': 'text/plain'}
