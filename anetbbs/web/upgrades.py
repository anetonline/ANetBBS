"""ANetBBS in-place upgrade — sysop UI + federation API.

Two halves living in the same module:

* **Public-ish API** at ``/api/releases/latest`` — returns JSON describing
  the newest ``ANetBBS-vX.Y[ab]Z.NN.tar.gz`` (beta/alpha) or
  ``ANetBBS-vX.Y.Z.tar.gz`` (stable, since v1.0.0) in the configured
  downloads directory. Every install exposes this. The canonical "what's
  the latest alpha?" answer comes from whichever host is configured as
  ``REGISTRY_URL``, but the endpoint runs everywhere so a private
  network of peers can serve their own line.
* **Sysop UI** at ``/admin/upgrades/`` — admin-only. Shows current
  ``VERSION``, polls the configured upstream, compares, and offers a
  one-click "Download & Install" that hands the version string to the
  privileged wrapper ``deploy/run_upgrade.sh``. The wrapper verifies the
  sha256 from the same API response before extracting the tarball, so
  a hijacked upstream still can't ship a tampered binary unless the
  sha256 it publishes matches.

Security note: the install endpoint shells out to
``sudo /opt/anetbbs/deploy/run_upgrade.sh <version>`` (path resolved at
runtime to whatever ``INSTALL_DIR`` is on this box). The sudoers file
shipped in ``deploy/sudoers.anetbbs`` grants the service user
passwordless execution of *only* that script with a strict version
regex enforced inside the script itself.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

import requests
from flask import (Blueprint, current_app, jsonify,
                   render_template, request, url_for)
from flask_login import login_required

from ..version import VERSION
from .preflight import _check_sudo_escalation


logger = logging.getLogger(__name__)

# Two blueprints share this module — one public-ish JSON API mounted at
# the root, and one admin UI mounted under /admin/. Keeping them in the
# same file means the version-parsing + tarball-scan helpers are shared
# without an awkward cross-module import.
upgrades_api_bp = Blueprint('upgrades_api', __name__)
upgrades_admin_bp = Blueprint('upgrades_admin', __name__,
                              url_prefix='/admin/upgrades')

# Set in the Dockerfile's ENV, unset on bare metal -- see
# anetbbs/web/control.py for the same runtime switch used by the
# service-restart side of the admin panel.
from ..runtime import RUNTIME as _RUNTIME  # noqa: E402


# === Version handling ========================================================

# Versions look like: v1.0a2.36 (alpha), v1.0b1.1 (beta), or v1.0.0 (a
# stable/full release, added for the v1.0.0 milestone -- Major.Minor +
# either ('a'/'b' + Phase + '.' + Point) for a beta/alpha build, or a
# plain '.' + Patch for a stable release).
# The leading "v" is optional: VERSION files have been written both ways
# (v1.1.72 shipped "1.1.72"), and an install that can't parse its own
# version can never be offered an update.
_VERSION_RE = re.compile(
    r'^v?(?P<major>\d+)\.(?P<minor>\d+)(?:'
    r'(?P<phase>[ab])(?P<phase_num>\d+)\.(?P<point>\d+)'
    r'|'
    r'\.(?P<patch>\d+)'
    r')$'
)


def _parse_version(s: str):
    """Return a 5-tuple (major, minor, phase_order, phase_num, point) or None.

    phase_order: 0=alpha, 1=beta, 2=stable/full-release -- so a stable
    v1.0.0 always outranks EVERY v1.0 alpha/beta build regardless of
    build number, and stable releases sort among themselves by patch
    number (phase_num slot doubles as the patch number, point fixed
    at 0). See this module's own docstring for why the version string
    itself doesn't carry a build counter for stable releases the way
    beta builds do -- v1.0.0/v1.0.1/... is plain semver-style, not a
    continuation of the beta build-number sequence.
    """
    if not s:
        return None
    m = _VERSION_RE.match(s.strip())
    if not m:
        return None
    major, minor = int(m.group('major')), int(m.group('minor'))
    if m.group('phase'):
        phase_order = 0 if m.group('phase') == 'a' else 1
        return (major, minor, phase_order,
                int(m.group('phase_num')), int(m.group('point')))
    return (major, minor, 2, int(m.group('patch')), 0)


def _same_version(a: str, b: str) -> bool:
    """True iff both parse and are the same release ("1.1.73" == "v1.1.73")."""
    pa, pb = _parse_version(a), _parse_version(b)
    return bool(pa and pb and pa == pb)


_SHA256_RE = re.compile(r'[0-9a-fA-F]{64}')


def _valid_sha256(value) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _release_metadata_problem(data) -> Optional[str]:
    """Why an upstream /api/releases/latest body can't be offered for
    install, or None if it can. A release is only ever shown or installed
    with a parseable version, a 64-hex sha256 and an http(s) .tar.gz URL."""
    if not isinstance(data, dict):
        return 'not a JSON object'
    if not _parse_version(str(data.get('version') or '')):
        return 'missing or invalid version'
    if not _valid_sha256(data.get('sha256')):
        return 'missing or invalid sha256'
    url = data.get('url')
    if not (isinstance(url, str) and url.startswith(('http://', 'https://'))
            and url.endswith('.tar.gz')):
        return 'missing or invalid download url'
    if not isinstance(data.get('size'), int) or data['size'] <= 0:
        return 'missing or invalid size'
    return None


def _version_newer(remote: str, local: str) -> bool:
    """True iff `remote` is strictly newer than `local`. Unparseable
    versions count as not-newer so we never offer a downgrade or junk."""
    r = _parse_version(remote)
    l = _parse_version(local)
    if not r or not l:
        return False
    return r > l


# === Tarball scan ============================================================

_TARBALL_RE = re.compile(
    r'^ANetBBS-(v\d+\.\d+(?:[ab]\d+\.\d+|\.\d+))\.tar\.gz$'
)


def _downloads_dir(cfg) -> Optional[str]:
    d = cfg.get('DOWNLOADS_DIR') or ''
    if not d:
        return None
    return os.path.realpath(d) if os.path.isdir(d) else None


def _sha256_of(path: str) -> Optional[str]:
    """Compute sha256 of a file. Try the cached sidecar first
    (Downloads page already writes one); otherwise compute live."""
    sidecar = path + '.sha256'
    if os.path.isfile(sidecar):
        try:
            with open(sidecar) as f:
                first = f.read().strip().split()
                if first and re.fullmatch(r'[0-9a-fA-F]{64}', first[0]):
                    return first[0].lower()
        except OSError:
            pass
    try:
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _scan_releases(cfg):
    """Return [{version, name, size, mtime, path}, ...] sorted newest-first
    by parsed version (NOT mtime — file mtimes are unreliable after rsync).
    """
    base = _downloads_dir(cfg)
    if not base:
        return []
    out = []
    try:
        for name in os.listdir(base):
            m = _TARBALL_RE.match(name)
            if not m:
                continue
            ver = m.group(1)
            parsed = _parse_version(ver)
            if not parsed:
                continue
            full = os.path.join(base, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({
                'version': ver,
                'name': name,
                'size': st.st_size,
                'mtime': st.st_mtime,
                'path': full,
                'parsed': parsed,
            })
    except OSError as exc:
        logger.warning('upgrades: scan of %s failed: %s', base, exc)
        return []
    out.sort(key=lambda r: r['parsed'], reverse=True)
    return out


def _latest_payload(req) -> Optional[dict]:
    """Build the public JSON body for the newest tarball."""
    cfg = current_app.config
    rows = _scan_releases(cfg)
    # Newest tarball with a computable sha256. A release is never
    # advertised without one: peers refuse to install it anyway, and an
    # unverifiable newest entry would otherwise hide a valid older one.
    top = sha = None
    for row in rows:
        sha = _sha256_of(row['path'])
        if _valid_sha256(sha):
            top = row
            break
        logger.warning('upgrades: not advertising %s: no valid sha256', row['name'])
    if top is None:
        return None
    # Build absolute URL pointing at our existing /downloads/ route so
    # peers can pull the tarball without needing direct fs access.
    url = (req.host_url.rstrip('/')
           + url_for('downloads.serve', filename=top['name']))
    # Detached OpenSSH signature published next to the tarball, if any.
    sig_url = None
    if os.path.isfile(top['path'] + '.sig'):
        sig_url = (req.host_url.rstrip('/')
                   + url_for('downloads.serve', filename=top['name'] + '.sig'))
    return {
        'version': top['version'],
        'name': top['name'],
        'url': url,
        'sha256': sha,
        'sig_url': sig_url,
        'size': top['size'],
        'published_at': datetime.utcfromtimestamp(top['mtime'])
                                .strftime('%Y-%m-%dT%H:%M:%SZ'),
        # Same version string doubles as the Docker image tag (see
        # docker/updater/upgrade.sh + .github/workflows/docker-build.yml)
        # -- container installs pull this tag instead of downloading
        # the tarball. No separate tracking needed since releases and
        # image builds share one version number.
        'docker_tag': top['version'],
        # The Windows installer of the same release, when published next
        # to the tarball (the Windows Control Center's updater reads this).
        'windows': _windows_installer(req, top),
    }


def _windows_installer(req, top) -> Optional[dict]:
    """ANetBBS-<version>-win64-setup.exe beside the release tarball, with
    its sha256 and optional OpenSSH signature, or None."""
    name = f"ANetBBS-{top['version']}-win64-setup.exe"
    path = os.path.join(os.path.dirname(top['path']), name)
    if not os.path.isfile(path):
        return None
    sha = _sha256_of(path)
    if not _valid_sha256(sha):
        logger.warning('upgrades: not advertising %s: no valid sha256', name)
        return None
    base = req.host_url.rstrip('/')
    sig_url = None
    if os.path.isfile(path + '.sig'):
        sig_url = base + url_for('downloads.serve', filename=name + '.sig')
    return {
        'name': name,
        'url': base + url_for('downloads.serve', filename=name),
        'sha256': sha,
        'sig_url': sig_url,
        'size': os.path.getsize(path),
    }


# === Public API endpoint =====================================================

@upgrades_api_bp.route('/api/releases/latest')
def releases_latest():
    """Return JSON describing the newest tarball this BBS is publishing.

    Body shape (200):
        {"version": "v1.0a2.42",
         "name": "ANetBBS-v1.0a2.42.tar.gz",
         "url": "https://your-registry-host/downloads/...",
         "sha256": "<hex>",
         "size": 7234574,
         "published_at": "2026-05-19T12:50:00Z"}

    404 with `{"detail": "no releases"}` when the directory is empty.
    """
    p = _latest_payload(request)
    if not p:
        return jsonify({'detail': 'no releases'}), 404
    return jsonify(p)


# === Sysop UI ================================================================

# Cache the upstream check briefly so a sysop spamming F5 doesn't hammer
# the update source. 30 seconds is fine for a registry (release cadence is
# days); a GitHub answer is kept 5 minutes, since GitHub allows an address
# only 60 unauthenticated API calls an hour. "Check now" always asks again.
_UPSTREAM_TTL_SEC = 30
_GITHUB_TTL_SEC = 300
_upstream_lock = threading.Lock()
_upstream_cache = {'ts': 0.0, 'url': '', 'data': None, 'error': None, 'ttl': _UPSTREAM_TTL_SEC}


def _sources(cfg):
    from ..release_source import sources
    return sources(cfg.get('REGISTRY_URL'), cfg.get('UPDATE_GITHUB_REPO'))


def _upstream_url(cfg) -> str:
    """The sources tried, in order, for the sysop to read."""
    return ', then '.join(s['label'] for s in _sources(cfg))


def _github_text(url):
    """A release's small .sha256 file (redirects stay on https)."""
    resp = requests.get(url, timeout=10, headers={'User-Agent': 'ANetBBS/upgrades'})
    if resp.status_code != 200 or not resp.url.startswith('https://'):
        raise OSError(f'{resp.status_code}')
    return resp.text[:4096]


def _fetch_source(src, cfg):
    """(data, error) from one source."""
    from ..release_source import SourceProblem, github_payload
    github = src['kind'] == 'github'
    headers = {'User-Agent': 'ANetBBS/upgrades'}
    if github:
        headers['Accept'] = 'application/vnd.github+json'
    try:
        resp = requests.get(src['url'], timeout=10, headers=headers)
        if resp.status_code == 404:
            return None, 'no releases yet'
        if resp.status_code != 200:
            return None, f'returned {resp.status_code}'
        data = resp.json()
        if github:
            data = github_payload(data, fetch_text=_github_text)
    except requests.RequestException as exc:
        return None, f'unreachable: {exc.__class__.__name__}'
    except SourceProblem as exc:
        return None, f'release metadata rejected: {exc}'
    except ValueError as exc:
        return None, f'sent non-JSON: {exc}'
    problem = _release_metadata_problem(data)
    if problem:
        return None, f'release metadata rejected: {problem}'
    data = dict(data, source=src['label'], source_kind=src['kind'])
    if not github:
        reg = cfg.get('REGISTRY_URL') or ''
        data['url'] = _align_scheme(data.get('url'), reg)
        if data.get('sig_url'):
            data['sig_url'] = _align_scheme(data['sig_url'], reg)
    return data, None


def _fetch_upstream(cfg, force: bool = False):
    """Return (data_or_none, error_or_none) from the first update source
    that answers with a usable release (see anetbbs/release_source.py).
    Caches briefly."""
    srcs = _sources(cfg)
    if not srcs:
        return None, ('no update source configured — set REGISTRY_URL or '
                      'UPDATE_GITHUB_REPO in Admin → Settings')
    key = ' '.join(s['url'] for s in srcs)
    now = time.time()
    with _upstream_lock:
        if (not force
                and _upstream_cache['url'] == key
                and now - _upstream_cache['ts'] < _upstream_cache.get('ttl', _UPSTREAM_TTL_SEC)):
            return _upstream_cache['data'], _upstream_cache['error']
    data, errors = None, []
    for src in srcs:
        data, err = _fetch_source(src, cfg)
        if data is not None:
            break
        errors.append(f"{src['label']}: {err}")
    err = None if data is not None else 'upstream ' + '; '.join(errors)
    if data is not None and errors:
        logger.info('upgrades: used %s (%s)', data['source'], '; '.join(errors))
    ttl = _GITHUB_TTL_SEC if data is not None and data['source_kind'] == 'github' else _UPSTREAM_TTL_SEC
    with _upstream_lock:
        _upstream_cache.update({'ts': now, 'url': key, 'data': data,
                                'error': err, 'ttl': ttl})
    return data, err


# Same shared gate every other admin blueprint uses. The old local version
# had an abort(401) branch for unauthenticated users, but every call site
# here is also @login_required (runs first, redirects before this is ever
# reached) -- that branch was dead code, not a reachable behavior, so this
# is a true no-op refactor for this file.
from .access_control import require_admin_or_403 as _require_admin


def _local_releases(cfg):
    """List local release tarballs (newest first by parsed version) for
    the rollback drawer. We only show OLDER-than-current ones since
    rolling forward is what /install does. Format mtime here so the
    template doesn't need a custom Jinja filter."""
    rows = _scan_releases(cfg)
    cur = _parse_version(VERSION)
    if not cur:
        return []
    rows = [r for r in rows if r['parsed'] < cur]
    from ..core.tz import fmt_eastern
    for r in rows:
        r['mtime_str'] = fmt_eastern(
            datetime.utcfromtimestamp(r['mtime']), '%Y-%m-%d %H:%M %Z')
    return rows[:3]


# Where the panel can't run the upgrade itself, the page says what does.
# The release's own updater the root wrapper runs, per system.
UPDATER = {'rcd': 'update-freebsd.sh', 'launchd': 'update-macos.sh'}

MANUAL_UPDATE = {
    'windows': ('On Windows, install updates from the ANetBBS Control Center on '
                'the BBS computer: Services -> Check for updates. Windows asks an '
                'administrator to approve the installer, which a web page can\'t do.'),
    'docker-single': ('In single-container mode, pull the new image tag and recreate '
                      'the container. See docs/22-containers.md.'),
}


@upgrades_admin_bp.route('/', methods=['GET'])
@login_required
def index():
    _require_admin()
    cfg = current_app.config
    upstream, err = _fetch_upstream(cfg, force=False)
    newer = bool(upstream
                 and _version_newer(upstream.get('version', ''), VERSION))
    same = bool(upstream and _same_version(upstream.get('version', ''), VERSION))
    return render_template('admin/upgrades.html',
                           current=VERSION,
                           same=same,
                           upstream=upstream,
                           upstream_url=_upstream_url(cfg),
                           upstream_error=err,
                           newer=newer,
                           rollback_candidates=[],   # web rollback disabled (see rollback())
                           manual_update=MANUAL_UPDATE.get(_RUNTIME),
                           updater=UPDATER.get(_RUNTIME, 'update.sh'))


@upgrades_admin_bp.route('/check', methods=['POST'])
@login_required
def check():
    _require_admin()
    cfg = current_app.config
    data, err = _fetch_upstream(cfg, force=True)
    body = {'current': VERSION,
            'upstream': data,
            'error': err,
            'newer': bool(data and _version_newer(data.get('version', ''),
                                                  VERSION))}
    return jsonify(body)


# === Install ================================================================

_INSTALL_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Real live outage (2026-10-28): this used to be a fixed /tmp path.
# anetbbs-web.service has PrivateTmp=yes, so the web process's own view
# of /tmp is a private mount namespace invisible to the rest of the
# system -- but the actual upgrade work happens in a separately-
# launched, detached systemd unit (deploy/run_upgrade.sh's own detach
# block) that resolves /tmp against the REAL, system-wide instance.
# Two different processes, two different "/tmp"s for the same literal
# path -- confirmed live via `systemd[...]: Failed to set up standard
# output: Permission denied`, exit 209/STDOUT. data/ is a real,
# non-virtualized directory every process agrees on regardless of any
# unit's PrivateTmp setting, already used for persistent app data, and
# already granted to anetbbs-web.service via ReadWritePaths=.
_UPGRADE_LOG_PATH = os.path.join(_INSTALL_ROOT, 'data', 'anetbbs_upgrade.log')  # nosec B108 -- transient progress log, safe to lose across reboot
_INSTALL_LOCK = threading.Lock()
_install_state = {'running': False, 'started_at': 0.0, 'version': ''}


def _reset_upgrade_log() -> None:
    """Truncate (or create) the upgrade log fresh for a new attempt.

    The detached root unit that does the real upgrade work (see
    deploy/run_upgrade.sh) also writes to this same file via systemd's
    StandardOutput=append:/StandardError=append: -- if a PAST attempt
    somehow left it root-owned (e.g. the file never existed yet and
    systemd itself created it before this web process ever got a
    chance to), a plain open(..., 'w') here would raise
    PermissionError instead of truncating. data/ itself is owned by
    the service user, so removing and recreating always succeeds even
    when the existing inode doesn't belong to us -- deleting a file
    only needs write permission on its CONTAINING directory, not on
    the file itself.

    Deliberately does NOT chmod the file permissive to cover the
    other direction (root writing to a file WE created) -- root
    always bypasses standard file permission checks regardless of
    mode, so no loosening is needed for that side, and a world-
    writable progress log is unnecessary exposure a security scan
    correctly flags (bandit B103) on a box with other local accounts.
    """
    try:
        open(_UPGRADE_LOG_PATH, 'w').close()
    except PermissionError:
        try:
            os.remove(_UPGRADE_LOG_PATH)
        except OSError:
            pass
        open(_UPGRADE_LOG_PATH, 'w').close()
    except OSError:
        return


def build_upgrade_cmd(wrapper: str, target: str, url: str, sha256: str,
                      sig_url: str = '') -> list:
    """Build the exact (unprivileged-prefix) command the real upgrade
    spawns, WITHOUT the leading ``sudo -n`` -- shared by
    ``_spawn_upgrade()`` below and ``preflight.py``'s sudo-escalation
    check, so the two can never drift out of sync.

    A SECOND real live outage (2026-10-28), separate from the one
    v1.1.59 fixed: this used to build a ``systemd-run --unit=... --wait
    --property=...`` command directly here, with the matching sudoers
    grant encoding those exact flags. When a *different* box's sudoers
    refresh (inside ``update.sh``) silently failed on one past upgrade
    while the rest of that upgrade still succeeded, the box was left
    running code that built a command its own stale sudoers grant no
    longer matched -- "sudo: a password is required", confirmed live.
    The auto-update button is the one thing that can never fix a
    sudoers problem via itself, so this exact class of bug could recur
    indefinitely every time the detachment mechanism's flags changed.

    Fixed by moving ALL of that detachment logic out of the sudo-gated
    command entirely, into ``deploy/run_upgrade.sh`` itself (see its
    own detach block for the full writeup) -- the script re-execs
    itself into a detached unit once it's already root, with no
    further sudo call needed. This function now just builds the one
    thing sudoers ever needs to grant, forever: the wrapper and its
    three plain arguments, nothing else.
    """
    cmd = [wrapper, target, url, sha256]
    if sig_url:
        cmd.append(sig_url)
    return cmd


_LOOPBACK_HOSTS = ('localhost', '127.0.0.1', '[::1]')


def _transport_ok(value: str, suffix: str) -> bool:
    """A download URL the root wrapper will accept: https, or plain http to
    this machine's own loopback (a hub whose REGISTRY_URL is
    http://localhost:<port>/). Mirrors deploy/run_upgrade.sh."""
    if not (isinstance(value, str) and value.endswith(suffix)):
        return False
    if re.search(r'[\s;&|`$<>"\'\\@]', value):
        return False
    if value.startswith('https://'):
        return True
    if not value.startswith('http://'):
        return False
    host = value[len('http://'):].split('/', 1)[0]
    if not re.fullmatch(r'(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?', host):
        return False
    return True


def _valid_sig_url(value) -> bool:
    return _transport_ok(value, '.tar.gz.sig')


def _align_scheme(url, registry_url: str):
    """The registry advertises URLs built from its own request, so a hub
    behind a reverse proxy without TRUST_PROXY_HEADERS says http:// for its
    public https host. When the advertised host is exactly the configured
    REGISTRY_URL host, use the scheme the sysop configured for it."""
    if not isinstance(url, str) or not url.startswith('http://'):
        return url
    reg = urlsplit(registry_url or '')
    if reg.scheme != 'https' or not reg.netloc:
        return url
    if urlsplit(url).netloc.lower() == reg.netloc.lower():
        return 'https://' + url[len('http://'):]
    return url


def _wrapper_path(cfg) -> str:
    """The root-owned upgrade wrapper sudoers grants (audit H-1). Never
    under INSTALL_DIR, and never written by this process."""
    from .privileged_paths import UPGRADE_WRAPPER
    return UPGRADE_WRAPPER


@upgrades_admin_bp.route('/install', methods=['POST'])
@login_required
def install():
    _require_admin()
    cfg = current_app.config
    if _RUNTIME in MANUAL_UPDATE:
        return jsonify({'ok': False, 'error': MANUAL_UPDATE[_RUNTIME]}), 501
    target = (request.form.get('version') or '').strip()
    if not _parse_version(target):
        return jsonify({'ok': False, 'error': 'bad version'}), 400

    upstream, err = _fetch_upstream(cfg, force=True)
    if err or not upstream:
        return jsonify({'ok': False, 'error': err or 'no upstream'}), 502
    if upstream.get('version') != target:
        return jsonify({'ok': False,
                        'error': 'upstream version mismatch — refresh page'}), 409
    if not _version_newer(target, VERSION):
        return jsonify({'ok': False,
                        'error': 'already at or ahead of upstream'}), 409

    # FreeBSD (rcd) and macOS (launchd) upgrade like systemd installs: sudo
    # runs the root-owned wrapper (deploy/freebsd/ or deploy/macos/
    # run_upgrade.sh), which runs that system's update script.
    if _RUNTIME not in ('systemd', 'rcd', 'launchd'):
        return _install_container(target, upstream)

    wrapper = _wrapper_path(cfg)
    if not os.path.isfile(wrapper):
        return jsonify({'ok': False,
                        'error': f'upgrade wrapper missing: {wrapper}'}), 500

    sudo_check = _check_sudo_escalation(cfg)
    if sudo_check['status'] == 'fail':
        error = sudo_check['detail']
        if sudo_check.get('fix'):
            error += ' — ' + sudo_check['fix']
        return jsonify({'ok': False, 'error': error}), 409

    sha256 = upstream.get('sha256') or ''
    url = upstream.get('url') or ''
    if not re.fullmatch(r'[0-9a-fA-F]{64}', sha256):
        return jsonify({'ok': False, 'error': 'upstream sha256 invalid'}), 502
    if not _transport_ok(url, '.tar.gz'):
        return jsonify({'ok': False,
                        'error': 'upstream url must be https '
                                 '(plain http only to this machine)'}), 502
    # Every input is validated before the install state changes, so an
    # early refusal can never leave "install already running" set.
    sig_url = upstream.get('sig_url') or ''
    if sig_url and not _valid_sig_url(sig_url):
        return jsonify({'ok': False, 'error': 'upstream signature url invalid'}), 502

    with _INSTALL_LOCK:
        if _install_state['running']:
            return jsonify({'ok': False,
                            'error': 'install already running'}), 409
        _install_state.update({'running': True,
                               'started_at': time.time(),
                               'version': target})

    # Truncate prior log, then spawn the wrapper detached so the HTTP
    # request doesn't get killed when update.sh restarts gunicorn.
    _reset_upgrade_log()
    _spawn_upgrade(wrapper, target, url, sha256, label='upgrade', sig_url=sig_url)
    return jsonify({'ok': True,
                    'log_url': url_for('upgrades_admin.log_tail')})


def _install_container(target, upstream):
    """Container-runtime counterpart of install() above. No tarball/
    sha256/wrapper concerns at all here -- Docker registries handle
    their own transport integrity over TLS, and `docker compose pull`
    does the fetching. Only meaningful for docker-single or
    docker-compose (systemd installs never hit this path).

    docker-single has no in-place self-upgrade button (see
    docs/22-containers.md) -- the sysop pulls + recreates the one
    container manually. Only docker-compose spawns an updater here.
    """
    if _RUNTIME != 'docker-compose':
        return jsonify({
            'ok': False,
            'error': ('Self-upgrade from the panel isn\'t available in '
                      'single-container mode -- pull the new image tag '
                      'and recreate the container manually. See '
                      'docs/22-containers.md.'),
        }), 501

    docker_tag = upstream.get('docker_tag') or target
    if not _parse_version(docker_tag):   # never pass an unvalidated tag on (audit L-8)
        return jsonify({'ok': False, 'error': 'upstream docker tag invalid'}), 502
    with _INSTALL_LOCK:
        if _install_state['running']:
            return jsonify({'ok': False,
                            'error': 'install already running'}), 409
        _install_state.update({'running': True,
                               'started_at': time.time(),
                               'version': target})
    _reset_upgrade_log()

    def _runner():
        try:
            from .control_docker import spawn_container_upgrade
            with open(_UPGRADE_LOG_PATH, 'a') as log:
                log.write(f'[{datetime.utcnow().isoformat()}Z] spawning '
                          f'container updater for tag {docker_tag}\n')
                log.flush()
                try:
                    name = spawn_container_upgrade(docker_tag)
                    log.write(f'[{datetime.utcnow().isoformat()}Z] '
                              f'updater container started: {name}\n'
                              f'(docker compose pull + up -d running '
                              f'detached -- this web container may '
                              f'restart momentarily once the new image '
                              f'is in place)\n')
                except Exception as exc:
                    log.write(f'\n[!] Could not start updater container: '
                              f'{exc}\n')
        except Exception as exc:
            try:
                with open(_UPGRADE_LOG_PATH, 'a') as log:
                    log.write(f'\n[runner] exception: {exc!r}\n')
            except OSError:
                pass
        finally:
            with _INSTALL_LOCK:
                _install_state['running'] = False

    threading.Thread(target=_runner, daemon=True,
                     name='anetbbs-container-upgrade').start()
    return jsonify({'ok': True,
                    'log_url': url_for('upgrades_admin.log_tail')})


def _spawn_upgrade(wrapper: str, target: str, url: str, sha256: str,
                   *, label: str, sig_url: str = '') -> None:
    """Spawn the privileged upgrade wrapper via sudo. The wrapper
    itself (``deploy/run_upgrade.sh``) is responsible for detaching
    into its own systemd unit before doing any real work -- this
    function no longer knows or cares how that's done.

    History, briefly (see ``deploy/run_upgrade.sh``'s own detach-block
    comment for the full writeup): the wrapper needs to survive
    ``update.sh``'s own restart of anetbbs-web partway through the
    upgrade, which means it can't still be a descendant of anetbbs-
    web's cgroup when that restart happens. Two different detachment
    mechanisms (``systemd-run --scope``, then
    ``systemd-run --unit=... --wait --property=...``) were both tried
    HERE, in the sudo-gated command itself -- and each time the
    mechanism changed, every existing install's sudoers grant had to
    change in lockstep via a successful ``update.sh`` run. When that
    refresh silently failed on one real box while the rest of that
    upgrade still succeeded, the box was left permanently stuck: new
    code building a command its own stale sudoers grant no longer
    matched, with no way to fix it short of a manual SSH session,
    confirmed live twice.

    Moving detachment into the wrapper script itself means the sudoers
    grant for this feature is now just the wrapper and its arguments --
    nothing that can ever drift out of sync with how detachment
    actually works internally again.
    """
    cmd = ['sudo', '-n'] + build_upgrade_cmd(wrapper, target, url, sha256, sig_url)

    def _runner():
        try:
            with open(_UPGRADE_LOG_PATH, 'a') as log:
                log.write(f'[{datetime.utcnow().isoformat()}Z] starting '
                          f'{label}: ' + ' '.join(cmd) + '\n')
                log.flush()
                proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                        close_fds=True, start_new_session=True)
                try:
                    proc.wait()
                except RuntimeError as _e:
                    # eventlet's hub raises "Second simultaneous read on fileno N"
                    # when its internal fd-monitoring conflicts with proc.wait().
                    # The upgrade wrapper has already re-exec'd itself into its
                    # own detached systemd unit by this point (see
                    # deploy/run_upgrade.sh), so this is non-fatal — drop it.
                    if 'simultaneous read' not in str(_e):
                        raise
                log.write(f'\n[{datetime.utcnow().isoformat()}Z] '
                          f'exit {proc.returncode}\n')
                if proc.returncode != 0:
                    # Check for the container/VPS sudo audit restriction.
                    # On LXC/OpenVZ hosts the kernel audit subsystem is
                    # unavailable; sudo fails before running our script.
                    try:
                        with open(_UPGRADE_LOG_PATH) as lf:
                            log_text = lf.read()
                    except OSError:
                        log_text = ''
                    if ('unable to change to root gid' in log_text
                            or 'sudoers_audit' in log_text):
                        log.write(
                            '\n[!] Web upgrade is not supported on this host.\n'
                            '    sudo cannot access the kernel audit subsystem\n'
                            '    (common on LXC/OpenVZ containers and some VPS).\n'
                            '    Run the upgrade manually from a terminal: download\n'
                            f'    the {target} tarball, extract it somewhere root-owned,\n'
                            '    and run its update.sh as root.\n'
                        )
        except Exception as exc:
            try:
                with open(_UPGRADE_LOG_PATH, 'a') as log:
                    log.write(f'\n[runner] exception: {exc!r}\n')
            except OSError:
                pass
        finally:
            with _INSTALL_LOCK:
                _install_state['running'] = False

    threading.Thread(target=_runner, daemon=True,
                     name=f'anetbbs-{label}').start()


@upgrades_admin_bp.route('/rollback', methods=['POST'])
@login_required
def rollback():
    """Downgrades are not available from the web.

    The privileged wrapper only installs releases newer than the one
    recorded as installed (audit H-1): a downgrade through it would let
    the service account put back a release with known problems. A sysop
    rolls back as root instead, by running the older release's update.sh.
    """
    _require_admin()
    return jsonify({'ok': False,
                    'error': ('Rolling back from the web is disabled: web upgrades only move '
                              'forward. To go back to an older release, extract it as root and '
                              'run its update.sh (sudo bash update.sh).')}), 409


# ANSI-escape stripper. update.sh's `info`/`ok`/`warn`/`fail` helpers
# emit colour codes that travel through into the upgrade log (see
# _UPGRADE_LOG_PATH) as literal `\033[…m` bytes. The browser renders
# those as glyphs,
# turning every "[INFO]" prefix into "[0;32m[INFO][0m".
# Strip them server-side so the JS only has to colour structural
# content, not work around terminal escapes.
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


@upgrades_admin_bp.route('/log', methods=['GET'])
@login_required
def log_tail():
    _require_admin()
    # Two logs: this process's own launch/exit lines (data/), and the
    # detached root unit's output, which lives in a root-owned directory
    # so root never writes through a path the service user controls.
    from .privileged_paths import ROOT_UPGRADE_LOG
    data = b''
    for path in (_UPGRADE_LOG_PATH, ROOT_UPGRADE_LOG):
        try:
            with open(path, 'rb') as f:
                data += f.read()[-200000:]
        except FileNotFoundError:
            continue
        except OSError as exc:
            data += f'(log read error: {exc})\n'.encode()
    if not data:
        data = b'(no log yet)\n'
    text = _ANSI_RE.sub('', data.decode('utf-8', errors='replace'))
    body = {'running': _install_state['running'],
            'version': _install_state['version'],
            'log': text}
    return jsonify(body)
