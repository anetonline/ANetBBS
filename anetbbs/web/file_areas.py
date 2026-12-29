# anetbbs/web/file_areas.py
"""
File-area browser — list FidoNet/local file areas, browse contents, download.

File areas store their binaries on disk under `area.storage_path` (set
manually by sysop or auto-defaulted by the TIC processor). We list directory
contents in the background and keep local snapshots so network storage
does not block a browser request.

Routes:
    /file-areas/                    list all areas (filtered by visibility)
    /file-areas/<id>                list files in one area
    /file-areas/<id>/<filename>     stream-download a file
    /file-areas/<id>/upload         POST file (where permission allows)
"""
import io
import json
import os
import secrets
import datetime
from functools import wraps
import stat
import threading
import sys
import time
from flask import (Blueprint, render_template, abort, send_from_directory,
                   redirect, url_for, flash, request, current_app, send_file,
                   session as flask_session)
from flask_login import login_required, current_user

from ..models import db, FileArea, TicFile, SharedFileLink, UserActivity, FileUpload, User
from ..features.archive_meta import extract_archive_description
from ..features.file_lock import lock_exclusive, unlock
from ..features.access_control import evaluate_access
from ..features.rate_limit import rate_limit, _user_or_ip
from ..features.i18n import translate
from ..features.file_ingest import (authorize_upload, submit_upload, UploadError,
    private_upload_path, withdraw_upload, _publication_lock, _target_directory)
from .list_pagination import ListPagination
from ..core.text_safety import strip_ctrla


_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}
FILES_PER_PAGE = 50
# Real gap found in a security/performance audit: the max source size
# thumbnail() will decode before downscaling -- see its own call site
# comment. 40 megapixels comfortably covers any real uploaded photo
# (a 40MP image is already a large professional camera's raw output)
# while still catching the "huge but not Pillow's-own-hard-limit-huge"
# range its built-in decompression-bomb guard only warns about.
_MAX_THUMBNAIL_SOURCE_PIXELS = 40_000_000


def _bump_file_ratio(user_id, *, bytes_col, files_col, bytes_delta):
    """Atomically increment one direction of a user's FileRatio counters.

    Real gap found in a security/performance audit: both call sites used
    to be a Python-side read-then-write (`r.bytes_x = (r.bytes_x or 0) +
    delta`) -- two concurrent downloads/uploads for the same user both
    reading the same starting value and both writing back `start +
    their_own_delta` lose one of the two increments, the same class of
    bug fixed in features/file_quota.py's consume_quota(). Rewritten as
    a single atomic SQL UPDATE so the database itself serializes
    concurrent increments instead of losing one to whichever request's
    write lands last. `bytes_col`/`files_col` are the FileRatio column
    objects to increment (FileRatio.bytes_downloaded/files_downloaded or
    FileRatio.bytes_uploaded/files_uploaded)."""
    from ..models import FileRatio

    row = FileRatio.query.filter_by(user_id=user_id).first()
    if row is None:
        row = FileRatio(user_id=user_id)
        db.session.add(row)
        db.session.commit()
    db.session.query(FileRatio).filter_by(user_id=user_id).update(
        {bytes_col: bytes_col + bytes_delta, files_col: files_col + 1},
        synchronize_session=False)
    db.session.commit()


def _is_image(name):
    return os.path.splitext(name.lower())[1] in _IMAGE_EXTS

file_areas_bp = Blueprint('file_areas', __name__, url_prefix='/file-areas')


def _oversized_upload(upload):
    """True if `upload` (a Werkzeug FileStorage) declares more bytes
    than UPLOAD_MAX_SIZE. Real gap found in a security/performance
    audit: unlike web/files.py's own gallery upload() (which already
    does this exact check), none of this module's three upload routes
    checked file size at all -- combined with no app-wide
    MAX_CONTENT_LENGTH existing either (also fixed this audit, see
    config.py), any authenticated user could fill the disk via any of
    these endpoints. Same seek-to-end technique as files.py's check."""
    upload.stream.seek(0, 2)
    size = upload.stream.tell()
    upload.stream.seek(0)
    max_size = current_app.config.get('UPLOAD_MAX_SIZE', 100 * 1024 * 1024)
    return size > max_size, max_size


def _visible_to(user, area):
    """Is this area browseable by this user?

    Scoped bug-fix (confirmed): this used to check only is_active +
    is_sysop_only, never area.min_access_level -- even though that column
    exists, defaults to 10, and is already enforced identically in the
    terminal client (bbs_ui.py). Left unfixed, the new file-search feature
    would inherit the same gap into new code.
    """
    if not area.is_active:
        return False
    return evaluate_access(user, area.min_access_level,
                           is_sysop_only=area.is_sysop_only,
                           bypass_admin=True)


def _hatch_if_network_area(area, dest_path, filename, description=None,
                            is_crash=False, is_hold=False):
    """Queue a freshly-saved file for outbound TIC distribution if its
    area belongs to an echomail network (e.g. ANN.FILES.*) -- purely
    local file areas (network_id is None) have no peers to hatch to.

    Best-effort: logs and swallows any error so a hatch failure never
    blocks the upload itself from succeeding.
    """
    _invalidate_listing(area)
    if area.network_id is None:
        return
    try:
        from ..echomail.tic import hatch_local_file
        hatch_local_file(area, dest_path, filename, description or '',
                         is_crash=is_crash, is_hold=is_hold)
    except Exception:
        current_app.logger.exception(
            'hatch_local_file failed for %s in area %s', filename, area.tag)


def _read_json_sidecar(path):
    """Plain, unlocked read of a JSON sidecar cache -- used where a
    momentarily-stale read is harmless (a cache-hit check that just
    falls back to re-computing on a miss), unlike the read-modify-write
    sites below which use the locked _update_json_sidecar instead."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _update_json_sidecar(path, mutate):
    """Read-modify-write a JSON sidecar cache file under an exclusive
    OS file lock (features.file_lock: flock on Linux, msvcrt on Windows).

    Real gap found in a security/performance audit: every *_cache
    helper below used to be a bare load-then-save pair, called with
    the read and write as two separate, unlocked steps -- two
    concurrent requests touching the SAME area (two uploads, an upload
    racing a manage/desc edit, two admins editing descriptions at
    once; this app runs multi-threaded/multi-worker) could both load
    the same starting snapshot, each apply their own change to their
    own in-memory copy, then each overwrite the file with THEIR view
    in turn -- whichever wrote last silently discarded the other
    request's change. Wrapping the read AND write in one flock-held
    critical section, with `mutate` re-applied against whatever is
    CURRENTLY on disk (not a possibly-stale copy read earlier,
    unlocked), closes that: concurrent updates now serialize instead
    of racing, and no caller's change is silently lost, whether it's
    an add/update OR a delete (mutate can pop a key just as easily as
    set one -- unlike a naive "merge my old snapshot back in", which
    can't distinguish "never loaded this key" from "deliberately
    removed it").

    mutate(dict) -> dict is called with the current on-disk content
    (freshly read under the lock; {} if missing/corrupt) and must
    return the new content to persist. Returns the new content, or {}
    on any I/O failure (best-effort, matches every *_cache helper's
    existing silent-failure behavior -- a sidecar-cache problem must
    never block an upload/delete/description edit).

    Locks a SEPARATE ".lock" file, not the JSON data file itself, and
    does a plain read ('r') + truncating write ('w') rather than
    locking one 'a+' fd and seek(0)/truncate()/write()-ing on it in
    place. An earlier version of this function did exactly that and
    LOOKED correct (the read-modify-write is still fully inside the
    flock-held section) but was empirically still racy under real
    concurrency -- confirmed via a 30-thread stress test that
    consistently dropped a handful of entries roughly 1 run in 5.
    Root cause: a file opened with 'a'/'a+' has O_APPEND set at the OS
    level, which forces the kernel to reposition to end-of-file on
    every write() *at write time*, regardless of any prior seek()/
    truncate() -- an interaction with Python's buffered TextIOWrapper
    that doesn't reliably behave like "seek(0) really means position
    0" for the write. Locking a separate, always-freshly-opened lock
    file and doing the actual data read/write as two ordinary,
    non-append opens sidesteps that interaction entirely. Verified via
    the same 30-thread stress test run 10+ times back to back with
    zero dropped entries after this change (see
    tests/test_file_areas_sidecar_cache_race.py).
    """
    if not path:
        return {}
    lock_path = path + '.lock'
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return {}
    try:
        lock_exclusive(lock_fd)
        try:
            data = {}
            if os.path.isfile(path):
                try:
                    with open(path, 'r', encoding='utf-8') as fh:
                        raw = fh.read()
                    data = json.loads(raw) if raw.strip() else {}
                    if not isinstance(data, dict):
                        data = {}
                except (OSError, ValueError):
                    data = {}
            new_data = mutate(data)
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump(new_data, fh)
            return new_data
        finally:
            unlock(lock_fd)
    except OSError:
        return {}
    finally:
        os.close(lock_fd)


_DESC_CACHE_FILENAME = '.descriptions.json'


def _desc_cache_path(area):
    if not area.storage_path:
        return None
    return os.path.join(area.storage_path, _DESC_CACHE_FILENAME)


def _clear_desc_cache(area):
    path = _desc_cache_path(area)
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


# Duplicate-content detection for this blueprint's three upload routes.
# There's no per-file DB row here (files are listed by scanning the
# directory at request time, see the module docstring), so this mirrors
# the ..descriptions.json cache above exactly, just keyed hash->filename
# instead of filename->description.
_HASH_CACHE_FILENAME = '.hashes.json'


def _hash_cache_path(area):
    if not area.storage_path:
        return None
    return os.path.join(area.storage_path, _HASH_CACHE_FILENAME)


def _check_and_record_dupe(area, dest, filename):
    """Hash *dest* (already saved), check the area's hash cache for a
    match, record the new hash either way. Returns the filename of an
    existing duplicate, or None. Best-effort -- never raises, a dedup
    failure should never block an upload."""
    try:
        from ..features.file_dedup import hash_file
        h = hash_file(dest)
        # The read (cache.get(h)) and write (cache[h] = filename) must
        # happen atomically under the SAME lock -- see
        # _update_json_sidecar's own docstring -- otherwise two
        # uploads racing each other could both read "no match yet"
        # before either recorded its own hash.
        found = {}

        def _mutate(cache):
            found['existing'] = cache.get(h)
            cache[h] = filename
            return cache

        _update_json_sidecar(_hash_cache_path(area), _mutate)
        existing = found.get('existing')
        return existing if existing != filename else None
    except Exception:
        current_app.logger.exception('dedup hash failed for %s in area %s',
                                     filename, area.tag)
        return None


def _receive_web_upload(area, endpoint):
    try:
        authorize_upload(current_user, area, password=request.form.get('password'))
    except UploadError as error:
        abort(error.status)
    upload = request.files.get('file')
    if not upload or not upload.filename:
        flash(translate('files.no_file', 'No file selected.'), 'danger')
        return redirect(url_for(endpoint, area_id=area.id))
    try:
        result = submit_upload(upload, current_user, area,
                               description=(request.form.get('description') or '').strip(),
                               password=request.form.get('password'),
                               is_crash=bool(request.form.get('hatch_crash')),
                               is_hold=bool(request.form.get('hatch_hold')))
        if result.pending:
            flash(translate('transfer.notice.pending', '{filename} uploaded — pending sysop approval.',
                            filename=result.entry.filename), 'info')
        else:
            flash(translate('transfer.notice.uploaded', 'Uploaded {filename}.',
                            filename=result.upload.original_filename), 'success')
    except UploadError as error:
        flash(translate(error.key, error.message), 'danger')
    except OSError:
        current_app.logger.exception('Private file intake failed')
        flash(translate('files.intake.failed', 'The upload could not be saved.'), 'danger')
    return redirect(url_for(endpoint, area_id=area.id))


def _refresh_file_reader():
    if current_user.is_authenticated:
        reader = db.session.get(User, current_user.id, populate_existing=True)
        if reader is None or not reader.is_active or reader.is_locked:
            abort(403)
        db.session.expire(reader, ['access_flags'])
        if reader.access_flags and reader.access_flags.no_files:
            abort(403)


def _area_reader_allowed(area, user, actor_is_fresh=False):
    """actor_is_fresh: `user` is a User the caller just reloaded with
    populate_existing in this same session (the terminal file list does,
    once, before checking every area), so it needn't be reloaded again."""
    if actor_is_fresh and isinstance(user, User):
        actor = user
    else:
        uid = user.get('id') if isinstance(user, dict) else getattr(user, 'id', None)
        actor = db.session.get(User, uid, populate_existing=True) if uid is not None else None
    if actor is None or not actor.is_active or actor.is_locked:
        return False
    if not actor_is_fresh:
        db.session.expire(actor, ['access_flags'])
    return (not (actor.access_flags and actor.access_flags.no_files)
            and (actor.is_admin or area.is_active)
            and evaluate_access(actor, area.min_access_level,
                                is_sysop_only=area.is_sysop_only, bypass_admin=True))


def _area_read_locked(view):
    """Do not expose a filesystem publication before its DB decision commits."""
    @wraps(view)
    def locked(area_id, *args, **kwargs):
        area = FileArea.query.get_or_404(area_id)
        if not area.storage_path:
            return view(area_id, *args, **kwargs)
        directory = _target_directory(area)
        with _publication_lock(directory):
            db.session.refresh(area)
            _refresh_file_reader()
            if _target_directory(area) != directory:
                abort(404)
            return view(area_id, *args, **kwargs)
    return locked


def _share_read_locked(view):
    @wraps(view)
    def locked(token):
        link = SharedFileLink.query.filter_by(token=token).first()
        if link is None or link.file_area is None:
            abort(404)
        area = link.file_area
        if not area.storage_path:
            abort(404)
        directory = _target_directory(area)
        with _publication_lock(directory):
            db.session.refresh(link)
            db.session.refresh(area)
            _refresh_file_reader()
            if link.file_area_id != area.id or _target_directory(area) != directory:
                abort(404)
            return view(token)
    return locked


_listing_init_lock = threading.Lock()


def _listing_cache():
    from ..features.file_listing_cache import FileListingCache
    app = current_app._get_current_object()
    with _listing_init_lock:
        if 'file_listing_cache' not in app.extensions:
            app.extensions['file_listing_cache'] = FileListingCache(
                os.path.join(app.config['DATA_DIR'], 'file-listings'))
    return app.extensions['file_listing_cache']


def _listing_key(area):
    # abspath is lexical: realpath would access the NAS on every request.
    return str(area.id) + ':' + os.path.abspath(area.storage_path or '')


def _visible_listing_files(area, files):
    """Apply publication decisions even to a stale/offline NAS snapshot.

    No filesystem calls belong on this path. An older private version must
    not hide a later authorized replacement with the same filename.
    """
    root = os.path.abspath(area.storage_path or '')
    quarantine = os.path.abspath(os.path.join(current_app.config['DATA_DIR'], 'file-queue'))
    try:
        private_root = os.path.commonpath((root, quarantine)) == quarantine
    except ValueError:
        private_root = False  # Different Windows drives cannot overlap.
    if private_root:
        return []
    latest = (db.session.query(db.func.max(FileUpload.id).label('id'))
              .filter(FileUpload.file_area_id == area.id)
              .group_by(FileUpload.filename).subquery())
    # A non-public latest row means "withdrawn" only when its binary was
    # moved out of the area (into private storage). Older FTP uploads to
    # sysop-only areas were recorded with is_public=False while the file
    # stayed in place; those must stay listed. String compare only.
    hidden = {name for name, path in db.session.query(FileUpload.filename, FileUpload.file_path)
              .join(latest, FileUpload.id == latest.c.id)
              .filter(FileUpload.is_public.is_not(True)).all()
              if not path or os.path.dirname(os.path.abspath(path)) != root}
    return [row for row in files if row['name'] not in hidden
            and not row['name'].startswith('.')
            and os.path.basename(row['name']) == row['name']]


def _cached_area(area):
    if not area.storage_path:
        return [], {'ready': True, 'pending': False, 'error': False}
    app = current_app._get_current_object()
    area_id = area.id
    storage_path = area.storage_path

    def scan(publish, rescan):
        with app.app_context():
            # Load a fresh ORM object in the background thread's own session.
            fresh = db.session.get(FileArea, area_id)
            if fresh is None or fresh.storage_path != storage_path:
                raise OSError('File area storage changed during refresh')
            if rescan:
                _clear_desc_cache(fresh)
            return _scan_area(fresh, publish=publish, strict=True,
                              deferred_errors=scan.deferred_errors)

    scan.deferred_errors = []
    files, state = _listing_cache().get(_listing_key(area), scan)
    return _visible_listing_files(area, files), state


def _invalidate_listing(area, rescan=False):
    try:
        _listing_cache().invalidate(_listing_key(area), rescan=rescan)
    except OSError:
        current_app.logger.exception('Cannot invalidate file listing for %s', area.tag)


def _area_file_stats(area, user=None, actor_is_fresh=False):
    """Use the same filtered NAS snapshot for terminal summary counts."""
    if not area.storage_path or (user is not None and not _area_reader_allowed(
            area, user, actor_is_fresh=actor_is_fresh)):
        return 0, 0
    files, _state = _cached_area(area)
    return len(files), sum(row['size'] for row in files)


def terminal_area_listing(area_id, user, wait=20.0, poll=0.25):
    """Terminal (ANSI/PETSCII) file list from the same local snapshot as the web.

    Blocking: call from a worker thread inside an app context. Returns the
    visible rows (name, size, description, mtime, is_image); an empty list
    when the reader may not see the area; None only when the area has no
    storage path or no listing exists yet (callers fall back to the
    database). Only a missing listing waits, up to ``wait`` seconds,
    for the background scan's first publish (filenames and sizes come before
    archive descriptions); a stale listing is shown at once and refreshed in
    the background. Nothing here touches the area's storage directly.
    """
    deadline = time.monotonic() + wait
    while True:
        area = db.session.get(FileArea, area_id, populate_existing=True)
        if area is None or not area.storage_path:
            return None
        if not _area_reader_allowed(area, user):
            return []
        files, state = _cached_area(area)
        if state['ready']:
            return files
        if state['error'] or time.monotonic() >= deadline:
            return files or None
        db.session.rollback()  # see the next poll's snapshot, not a stale read
        time.sleep(poll)


def _scan_area(area, publish=None, strict=False, deferred_errors=None, user=None):
    """Preserve upstream background scans behind the publication barrier."""
    if not area.storage_path:
        return []
    directory = _target_directory(area)
    with _publication_lock(directory):
        db.session.refresh(area)
        if _target_directory(area) != directory:
            return []
        if user is not None and not _area_reader_allowed(area, user):
            return []
        pending = []
        out = _scan_area_unlocked(area, publish, strict, deferred_errors, extract_later=pending)
    # Archive description extraction (up to 64 MB per file) runs after the
    # publication lock is released so uploads/downloads don't wait on it.
    _extract_missing_descriptions(area, pending, deferred_errors)
    return out


def _scan_area_unlocked(area, publish=None, strict=False, deferred_errors=None,
                        extract_later=None):
    """Scan once per refresh, publishing metadata before archive extraction.

    Existing TIC and manual description caches keep their precedence. A
    single scandir stat per entry replaces the old isfile + stat pair.
    """
    if not area.storage_path:
        return []
    tic_descs = {t.filename: t.description or '' for t in
                 TicFile.query.filter_by(file_area_id=area.id, status='filed').all()}
    cache = _read_json_sidecar(_desc_cache_path(area))
    out = []
    missing = []
    try:
        with os.scandir(area.storage_path) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith('.') or private_upload_path(entry.path, area.storage_path):
                    continue
                try:
                    st = entry.stat()
                    if not stat.S_ISREG(st.st_mode):
                        continue
                except FileNotFoundError:
                    continue  # Removed while scanning.
                except OSError:
                    if strict:
                        raise
                    continue
                description = tic_descs.get(name, '')
                cached = cache.get(name)
                valid = (isinstance(cached, dict)
                         and cached.get('mtime') == int(st.st_mtime)
                         and cached.get('size') == st.st_size)
                if not description and valid:
                    description = cached.get('description', '') or ''
                # Descriptions cached (or TIC-filed) before Ctrl-A codes
                # were stripped at extraction still carry them.
                description = strip_ctrla(description)
                row = {'name': name, 'size': st.st_size,
                       'mtime': datetime.datetime.fromtimestamp(st.st_mtime),
                       'description': description, 'is_image': _is_image(name)}
                out.append(row)
                if not description and not valid:
                    missing.append((row, entry.path, st))
    except OSError:
        if strict:
            raise
        return []
    out.sort(key=lambda row: row['name'])
    if publish:
        publish(out)
    if extract_later is not None:
        extract_later.extend(missing)
        return out
    _extract_missing_descriptions(area, missing, deferred_errors)
    return out


def _extract_missing_descriptions(area, missing, deferred_errors=None):
    updates = {}
    for row, full, st in missing:
        # Avoid probing multi-GB disk images for archive descriptions.
        # Manual/TIC descriptions still work regardless of file size.
        description = ''
        if st.st_size <= 64 * 1024 * 1024:
            try:
                if deferred_errors is None:
                    description = extract_archive_description(full) or ''
                else:
                    description = extract_archive_description(full, raise_errors=True) or ''
            except Exception:
                if deferred_errors is None:
                    current_app.logger.exception('Description extraction failed: %s', full)
                else:
                    deferred_errors.append(('Description extraction failed: ' + full,
                                            sys.exc_info()))
        description = strip_ctrla(description)
        row['description'] = description
        updates[row['name']] = {'mtime': int(st.st_mtime), 'size': st.st_size,
                                'description': description}
    if updates:
        def mutate(cache):
            cache.update(updates)
            return cache
        _update_json_sidecar(_desc_cache_path(area), mutate)


@file_areas_bp.route('/')
@login_required
def index():
    from ..models import FileAreaCategory
    areas = (FileArea.query.filter_by(is_active=True)
             .order_by(FileArea.sort_order, FileArea.tag).all())
    visible = [a for a in areas if _visible_to(current_user, a)]
    # Annotate with file count for the listing page.
    rows = []
    for a in visible:
        files, state = _cached_area(a)
        rows.append({'area': a, 'count': len(files),
                     'total_size': sum(f['size'] for f in files),
                     'listing_state': state})
    # Grouped-by-category display, same flat walk-and-bucket shape
    # games.py's own lobby() route + templates/games/lobby.html already
    # established for door games -- added because file areas had no
    # grouping concept at all until a sysop pointed out the gap. Unlike
    # the terminal's as_submenu drill-down, a web page has no "typed
    # number" constraint, so every category just gets its own section
    # header here, collapsed or not.
    categories = FileAreaCategory.query.order_by(
        FileAreaCategory.sort_order, FileAreaCategory.name).all()
    cat_names = {c.slug: c.name for c in categories}
    cat_names['other'] = 'Other'
    grouped = {}
    for row in rows:
        grouped.setdefault(row['area'].category or 'other', []).append(row)
    # Walk categories in THEIR configured sort_order, not in the order
    # their areas happen to appear -- a category could otherwise render
    # out of its configured position if an area in a later category
    # happened to sort earlier by its own FileArea.sort_order/tag.
    cat_order = [c.slug for c in categories if c.slug in grouped]
    for slug in grouped:
        if slug not in cat_order:
            cat_order.append(slug)
    return render_template('file_areas/index.html', rows=rows, grouped=grouped,
                           cat_order=cat_order, cat_names=cat_names,
                           listing_pending=any(r['listing_state']['pending']
                                               and not r['listing_state']['ready']
                                               for r in rows))


@file_areas_bp.route('/<int:area_id>')
@login_required
def view_area(area_id):
    area = FileArea.query.get_or_404(area_id)
    if not _visible_to(current_user, area):
        abort(403)
    files, listing_state = _cached_area(area)
    sort = request.args.get('sort', '-date')
    if sort not in ('name', '-name', 'date', '-date', 'size', '-size'):
        sort = '-date'
    reverse = sort.startswith('-')
    key = sort.lstrip('-')
    key_fns = {
        'name': lambda f: f['name'].lower(),
        'date': lambda f: f['mtime'],
        'size': lambda f: f['size'],
    }
    files = sorted(files, key=key_fns.get(key, key_fns['date']), reverse=reverse)

    page = request.args.get('page', 1, type=int)
    pagination = ListPagination(page, FILES_PER_PAGE, len(files))
    page_files = pagination.slice(files)

    return render_template('file_areas/area.html', area=area, files=page_files,
                           sort=sort, pagination=pagination,
                           listing_state=listing_state)


@file_areas_bp.route('/<int:area_id>/rescan-descriptions', methods=['POST'])
@login_required
def rescan_descriptions(area_id):
    """Sysop-only: drop the cached FILE_ID.DIZ descriptions for this area
    and re-extract from disk. Useful after dropping files in directly (no
    TIC, no web upload) or after replacing an archive."""
    if not getattr(current_user, 'is_admin', False):
        abort(403)
    area = FileArea.query.get_or_404(area_id)
    _invalidate_listing(area, rescan=True)
    _cached_area(area)
    flash('File descriptions will be refreshed in the background.', 'success')
    return redirect(url_for('file_areas.view_area', area_id=area.id))


@file_areas_bp.route('/<int:area_id>/<path:filename>')
@login_required
@_area_read_locked
def download(area_id, filename):
    area = FileArea.query.get_or_404(area_id)
    if not _visible_to(current_user, area):
        abort(403)
    if not area.storage_path or not os.path.isdir(area.storage_path):
        abort(404)

    # Real Low finding from a security/performance audit (2026-09-02):
    # this compared a lexically-normalized path (normpath, does not
    # resolve symlinks) against a fully symlink-resolved prefix
    # (realpath) -- if storage_path itself is ever configured behind a
    # symlink, the two sides silently mismatch (fails closed -- every
    # download/thumbnail/share 404s -- not a security hole, but worth
    # the same realpath() on both sides for consistency).
    full = os.path.realpath(os.path.join(area.storage_path, filename))
    if private_upload_path(full, area.storage_path) or not full.startswith(os.path.realpath(area.storage_path) + os.sep):
        abort(404)
    if not os.path.isfile(full):
        abort(404)

    # Optional download ratio enforcement (Synchronet/Mystic style).
    # Sysop turns it on by setting RATIO_MIN (e.g. 0.05 means user must
    # have uploaded at least 5% of what they've downloaded). Sysops are
    # always exempt.
    try:
        ratio_min_raw = current_app.config.get('RATIO_MIN') or \
                        os.environ.get('RATIO_MIN', '')
        ratio_min = float(ratio_min_raw) if ratio_min_raw else 0.0
    except (TypeError, ValueError):
        ratio_min = 0.0
    if (ratio_min > 0 and not getattr(current_user, 'is_admin', False)):
        try:
            from ..models import FileRatio
            r = FileRatio.query.filter_by(user_id=current_user.id).first()
            ul = (r.bytes_uploaded if r else 0) or 0
            dl = (r.bytes_downloaded if r else 0) or 0
            file_size = os.path.getsize(full)
            projected_dl = dl + file_size
            if projected_dl > 0 and (ul / projected_dl) < ratio_min:
                flash(
                    f'Your upload/download ratio is below the required '
                    f'{ratio_min:.2f}. Upload some files first to unlock '
                    f'downloads.', 'danger')
                return redirect(url_for('file_areas.view_area',
                                        area_id=area.id))
        except Exception:
            # Real gap found in a full file-areas audit: this fails
            # open (same convention as the virus-scan/archive-integrity
            # blocks below, deliberate there) but, unlike those, was
            # completely silent -- a real bug in the FileRatio lookup
            # would disable ratio enforcement with zero trace anywhere.
            current_app.logger.exception(
                'ratio check crashed; allowing download (fail-open)')

    # Daily download quota (FR: Firehawke, 2026-07-24) -- see
    # features/file_quota.py's module docstring for the tier-resolution
    # rule. Checked before the counter bump below so a rejected
    # download doesn't get counted.
    from ..features.file_quota import check_quota, consume_quota
    file_size = os.path.getsize(full)
    ok, quota_msg = check_quota(current_user, file_size)
    if not ok:
        flash(quota_msg, 'danger')
        return redirect(url_for('file_areas.view_area', area_id=area.id))

    # Bump download counter (best-effort).
    try:
        from ..models import FileRatio
        _bump_file_ratio(current_user.id,
                        bytes_col=FileRatio.bytes_downloaded,
                        files_col=FileRatio.files_downloaded,
                        bytes_delta=file_size)
    except Exception:
        # Real gap found in a security/performance audit: same class as
        # the ratio-check gap above (see its own comment) -- fails open
        # (a broken ratio counter shouldn't block a legitimate
        # download) but must still be logged, or a real bug here
        # silently stops tracking every download with zero trace.
        db.session.rollback()
        current_app.logger.exception(
            'download ratio-counter bump crashed for user %s', current_user.id)
    consume_quota(current_user, file_size)

    # Real gap found live (broader logging audit, 2026-10-26): this is
    # THE route every real web file-area download goes through, and it
    # never wrote a UserActivity row at all -- only the FileRatio
    # lifetime counter above, which has no per-event timestamp and
    # can't answer "what did this caller do" or "downloads today".
    # Logged here (about to serve), matching the same "count before
    # transfer" convention as the ratio/quota bumps above -- so an
    # aborted mid-stream download still counts, consistent with every
    # other download path in this codebase. caller_log_id correlates
    # this to the admin caller-log drill-down, same flask_session-
    # stashed id auth.py's login route sets.
    try:
        db.session.add(UserActivity(
            user_id=current_user.id, activity_type='file_download',
            details=f'{area.name}: {filename}', service='web',
            ip_address=_client_ip(),
            caller_log_id=flask_session.get('caller_log_id')))
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'file_download activity log failed for user %s', current_user.id)

    # send_from_directory handles directory traversal safely.
    return send_from_directory(area.storage_path, filename, as_attachment=True)


@file_areas_bp.route('/<int:area_id>/thumb/<path:filename>')
@login_required
@_area_read_locked
def thumbnail(area_id, filename):
    """Serve a 256-px thumbnail for an image file in this area.

    Lazy-generated and cached on disk under storage_path/.thumbs/. Falls
    back to redirecting to the full file if Pillow is missing or the
    source isn't a recognized image."""
    area = FileArea.query.get_or_404(area_id)
    if not _visible_to(current_user, area):
        abort(403)
    if not area.storage_path or not os.path.isdir(area.storage_path):
        abort(404)
    if not _is_image(filename):
        abort(404)

    src = os.path.realpath(os.path.join(area.storage_path, filename))
    # Defense against path traversal — confirm src is inside storage_path.
    if private_upload_path(src, area.storage_path) or not src.startswith(os.path.realpath(area.storage_path) + os.sep):
        abort(404)
    if not os.path.isfile(src):
        abort(404)

    thumb_dir = os.path.join(area.storage_path, '.thumbs')
    thumb_path = os.path.join(thumb_dir, os.path.basename(filename) + '.png')

    # Regenerate if missing or stale.
    try:
        src_mtime = os.path.getmtime(src)
        thumb_mtime = os.path.getmtime(thumb_path) if os.path.exists(thumb_path) else 0
        if thumb_mtime < src_mtime:
            try:
                from PIL import Image
            except ImportError:
                # Pillow not available — fall back to the raw file
                return send_from_directory(area.storage_path, filename)
            os.makedirs(thumb_dir, exist_ok=True)
            with Image.open(src) as im:
                # Real gap found in a security/performance audit:
                # Image.open() itself is lazy (header-only, cheap) --
                # the expensive full pixel decode only happens on the
                # first operation that actually needs pixel data, here
                # thumbnail(). Pillow's own built-in decompression-bomb
                # guard (Image.MAX_IMAGE_PIXELS) only *warns* between 1x
                # and 2x its default threshold (~179 megapixels) and
                # only raises above 2x -- a merely huge (not maximally
                # huge) crafted or malformed image in that warn-only
                # range would still fully decode into memory before
                # ever getting downscaled to a 256px thumbnail. Check
                # the cheap header-reported dimensions before triggering
                # that decode, and skip straight to the raw-file
                # fallback (same one already used below for any other
                # failure) rather than decoding something this large
                # just to immediately shrink it.
                width, height = im.size
                if width * height > _MAX_THUMBNAIL_SOURCE_PIXELS:
                    raise ValueError(
                        f'source image too large for thumbnailing: '
                        f'{width}x{height}')
                im.thumbnail((256, 256))
                if im.mode in ('RGBA', 'LA', 'P'):
                    im = im.convert('RGBA')
                else:
                    im = im.convert('RGB')
                buf = io.BytesIO()
                im.save(buf, format='PNG', optimize=True)
                with open(thumb_path, 'wb') as f:
                    f.write(buf.getvalue())
    except Exception:
        # Any failure: serve the original. Logged at debug level, not
        # exception/warning -- this path is also hit routinely by the
        # (expected, not a bug) oversized-source-image rejection above
        # for any large legitimate photo, so logging it at a visible
        # level by default would just be noise; debug still makes a
        # genuinely unexpected Pillow/permissions failure discoverable
        # without normal operation flooding the log.
        current_app.logger.debug(
            'thumbnail generation failed for %s in area %s; serving original',
            filename, area.tag, exc_info=True)
        return send_from_directory(area.storage_path, filename)
    return send_file(thumb_path, mimetype='image/png',
                     max_age=86400)


@file_areas_bp.route('/<int:area_id>/upload', methods=['POST'])
@login_required
@rate_limit('file_area_upload', limit=20, window=300, key_fn=_user_or_ip)
def upload(area_id):
    area = FileArea.query.get_or_404(area_id)
    return _receive_web_upload(area, 'file_areas.view_area')



# ---------------------------------------------------------------------------
# Shared file links (peer-to-peer / anonymous-access shares)
# ---------------------------------------------------------------------------

def _client_ip():
    # Real gap found in a full auth-security audit: this trusted a
    # client-supplied X-Forwarded-For header unconditionally, with no
    # trusted-proxy boundary -- anyone could pollute last_accessed_ip's
    # audit trail with an arbitrary fake address. web_app.py's ProxyFix
    # (opt-in via TRUST_PROXY_HEADERS) is now the only place XFF is
    # trusted, rewriting request.remote_addr itself when the sysop has
    # confirmed Flask sits behind their own trusted proxy -- see
    # web/auth.py's _client_ip() for the full writeup of this same fix.
    return request.remote_addr or ''


@file_areas_bp.route('/<int:area_id>/share/<path:filename>', methods=['POST'])
@login_required
@_area_read_locked
def create_share(area_id, filename):
    """Mint a SharedFileLink token for one file in this area.

    Form fields (all optional): note, hours_valid, max_downloads.
    """
    area = FileArea.query.get_or_404(area_id)
    if not _visible_to(current_user, area):
        abort(403)
    if not area.storage_path or not os.path.isdir(area.storage_path):
        flash('File not found.', 'danger')
        return redirect(url_for('file_areas.view_area', area_id=area.id))

    # Real gap found in a full application-wide access-control audit:
    # this route never applied the same normpath+realpath traversal
    # guard download()/thumbnail() (above) already use -- a crafted
    # `filename` (e.g. `../../../etc/passwd`) made the existence check
    # an oracle (success/failure reveals whether an arbitrary path
    # exists on the server) and would have persisted a SharedFileLink
    # pointing outside the area's storage directory either way.
    # Real Low finding from a security/performance audit (2026-09-02):
    # this compared a lexically-normalized path (normpath, does not
    # resolve symlinks) against a fully symlink-resolved prefix
    # (realpath) -- if storage_path itself is ever configured behind a
    # symlink, the two sides silently mismatch (fails closed -- every
    # download/thumbnail/share 404s -- not a security hole, but worth
    # the same realpath() on both sides for consistency).
    full = os.path.realpath(os.path.join(area.storage_path, filename))
    if private_upload_path(full, area.storage_path) or not full.startswith(os.path.realpath(area.storage_path) + os.sep):
        flash('File not found.', 'danger')
        return redirect(url_for('file_areas.view_area', area_id=area.id))
    if not os.path.isfile(full):
        flash('File not found.', 'danger')
        return redirect(url_for('file_areas.view_area', area_id=area.id))

    note = (request.form.get('note') or '').strip()[:200]
    hours = request.form.get('hours_valid', type=int)
    max_dl = request.form.get('max_downloads', type=int)
    expires = (datetime.datetime.utcnow() + datetime.timedelta(hours=hours)
               if hours else None)

    token = secrets.token_urlsafe(16)
    link = SharedFileLink(
        token=token,
        created_by_id=current_user.id,
        file_area_id=area.id,
        filename=filename,
        note=note or None,
        expires_at=expires,
        max_downloads=max_dl,
    )
    db.session.add(link)
    db.session.commit()
    share_url = url_for('file_areas.fetch_shared', token=token, _external=True)
    flash(f'Share link created: {share_url}', 'success')
    return redirect(url_for('file_areas.view_area', area_id=area.id))


@file_areas_bp.route('/shared/<token>')
@_share_read_locked
def fetch_shared(token):
    """Anonymous download endpoint — no login_required."""
    link = SharedFileLink.query.filter_by(token=token).first()
    if link is None or not link.is_valid:
        abort(404)
    area = link.file_area
    if not area or not area.storage_path or not os.path.isdir(area.storage_path):
        abort(404)
    # Defense-in-depth: create_share() now blocks a traversal filename
    # from ever being stored, but re-check here too in case a
    # SharedFileLink row predates that fix.
    fpath = os.path.realpath(os.path.join(area.storage_path, link.filename))
    if private_upload_path(fpath, area.storage_path) or not fpath.startswith(os.path.realpath(area.storage_path) + os.sep):
        abort(404)
    if not os.path.isfile(fpath):
        abort(404)
    # Daily download quota: this endpoint has no logged-in requester to
    # charge, so attribute it to the share's creator instead -- without
    # this, any user could self-issue a share link for a file they can
    # already see and re-fetch it anonymously to route unlimited
    # downloads around their own quota. Real gap found in a pre-release
    # audit.
    from ..features.file_quota import check_quota, consume_quota
    from ..models import User as _User
    creator = _User.query.get(link.created_by_id)
    if creator is not None:
        file_size = os.path.getsize(fpath)
        ok, _quota_msg = check_quota(creator, file_size)
        if not ok:
            abort(429)
    # Update audit fields BEFORE serving so the count is right even if the
    # user aborts the download mid-stream.
    link.download_count = (link.download_count or 0) + 1
    link.last_accessed_at = datetime.datetime.utcnow()
    link.last_accessed_ip = _client_ip()
    # Real gap found live (2026-09-29, building anetbbs-monitor's stats
    # panel): 'file_download' is listed in UserActivity's own docstring
    # as a common activity_type value but was never actually written
    # anywhere -- download_count is a lifetime cumulative counter with
    # no per-event timestamped row, so there was no way to compute a
    # real "downloads today" number. user_id is None (the downloader
    # here is always anonymous by design -- see the quota comment above
    # attributing usage to the share's creator instead).
    from ..models import UserActivity
    db.session.add(UserActivity(
        user_id=None, activity_type='file_download',
        details=f'shared_file_link_id={link.id}: {link.filename}',
        service='web'))
    db.session.commit()
    if creator is not None:
        consume_quota(creator, file_size)
    return send_from_directory(area.storage_path, link.filename,
                               as_attachment=True)


@file_areas_bp.route('/shares')
@login_required
def my_shares():
    """User's own active and past shares."""
    rows = (SharedFileLink.query
            .filter_by(created_by_id=current_user.id)
            .order_by(SharedFileLink.created_at.desc()).all())
    return render_template('file_areas/my_shares.html', rows=rows)


@file_areas_bp.route('/shares/<int:link_id>/revoke', methods=['POST'])
@login_required
def revoke_share(link_id):
    link = SharedFileLink.query.get_or_404(link_id)
    if link.created_by_id != current_user.id and \
            not getattr(current_user, 'is_admin', False):
        abort(403)
    link.is_revoked = True
    db.session.commit()
    flash('Share link revoked.', 'success')
    return redirect(url_for('file_areas.my_shares'))


# ---------------------------------------------------------------------------
# Sysop file management (list / delete / edit desc / upload inside an area)
# ---------------------------------------------------------------------------

@file_areas_bp.route('/<int:area_id>/manage')
@login_required
def manage_files(area_id):
    if not getattr(current_user, 'is_admin', False):
        abort(403)
    area = FileArea.query.get_or_404(area_id)
    files, listing_state = _cached_area(area)
    return render_template('file_areas/manage.html', area=area, files=files,
                           listing_state=listing_state)


@file_areas_bp.route('/<int:area_id>/manage/delete', methods=['POST'])
@login_required
def manage_delete(area_id):
    if not getattr(current_user, 'is_admin', False):
        abort(403)
    area = FileArea.query.get_or_404(area_id)
    filename = request.form.get('filename', '')
    if not filename or filename.startswith('.') or os.sep in filename:
        flash('Invalid filename.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    if not area.storage_path:
        flash('No storage path set for this area.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    # Real Low finding from a security/performance audit (2026-09-02):
    # this compared a lexically-normalized path (normpath, does not
    # resolve symlinks) against a fully symlink-resolved prefix
    # (realpath) -- if storage_path itself is ever configured behind a
    # symlink, the two sides silently mismatch (fails closed -- every
    # download/thumbnail/share 404s -- not a security hole, but worth
    # the same realpath() on both sides for consistency).
    full = os.path.realpath(os.path.join(area.storage_path, filename))
    if private_upload_path(full, area.storage_path) or not full.startswith(os.path.realpath(area.storage_path) + os.sep):
        flash('Invalid path.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    if not os.path.isfile(full):
        flash(f'{filename} not found.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    try:
        # Recheck under the same barrier as publication, so a concurrent
        # upload cannot become a tracked publication between lookup/unlink.
        with _publication_lock(_target_directory(area)):
            record = FileUpload.query.filter_by(file_path=full, is_public=True).populate_existing().first()
            if record is None:
                os.remove(full)
                # Legacy rows (e.g. sysop-only FTP uploads recorded as not
                # public) that still point at the removed file.
                FileUpload.query.filter_by(file_path=full).filter(
                    FileUpload.is_public.is_not(True)).delete(synchronize_session=False)
                db.session.commit()
        if record is not None:
            # This acquires its own barrier and rechecks the publication.
            withdraw_upload(record, current_user)

        def _mutate(cache):
            cache.pop(filename, None)
            return cache
        _update_json_sidecar(_desc_cache_path(area), _mutate)
        _invalidate_listing(area)
        flash(f'Deleted {filename}.', 'success')
    except OSError as exc:
        flash(f'Delete failed: {exc}', 'danger')
    return redirect(url_for('file_areas.manage_files', area_id=area.id))


@file_areas_bp.route('/<int:area_id>/manage/desc', methods=['POST'])
@login_required
def manage_desc(area_id):
    if not getattr(current_user, 'is_admin', False):
        abort(403)
    area = FileArea.query.get_or_404(area_id)
    filename = request.form.get('filename', '')
    description = (request.form.get('description') or '').strip()
    if not filename or filename.startswith('.') or os.sep in filename:
        flash('Invalid filename.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    if not area.storage_path:
        flash('No storage path set.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    # Real gap found in a full file-areas audit: every sibling route that
    # touches a file by name in this module (manage_delete, download,
    # create_share, fetch_shared, thumbnail) does this normpath+realpath
    # confinement check before touching the filesystem -- this one only
    # had the os.sep/leading-dot check above, not the full guard. Not
    # currently exploitable on this Linux-only deployment (no os.sep
    # means no way to leave the directory), but kept consistent with the
    # established pattern rather than relying on that.
    # Real Low finding from a security/performance audit (2026-09-02):
    # this compared a lexically-normalized path (normpath, does not
    # resolve symlinks) against a fully symlink-resolved prefix
    # (realpath) -- if storage_path itself is ever configured behind a
    # symlink, the two sides silently mismatch (fails closed -- every
    # download/thumbnail/share 404s -- not a security hole, but worth
    # the same realpath() on both sides for consistency).
    full = os.path.realpath(os.path.join(area.storage_path, filename))
    if private_upload_path(full, area.storage_path) or not full.startswith(os.path.realpath(area.storage_path) + os.sep):
        flash('Invalid path.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    if not os.path.isfile(full):
        flash(f'{filename} not found.', 'danger')
        return redirect(url_for('file_areas.manage_files', area_id=area.id))
    try:
        st = os.stat(full)
        entry = {
            'mtime': int(st.st_mtime),
            'size': st.st_size,
            'description': description,
        }

        def _mutate(cache, entry=entry):
            cache[filename] = entry
            return cache
        _update_json_sidecar(_desc_cache_path(area), _mutate)
        _invalidate_listing(area)
        flash(f'Description updated for {filename}.', 'success')
    except OSError as exc:
        flash(f'Failed: {exc}', 'danger')
    return redirect(url_for('file_areas.manage_files', area_id=area.id))


@file_areas_bp.route('/<int:area_id>/manage/upload', methods=['POST'])
@login_required
@rate_limit('file_area_upload', limit=20, window=300, key_fn=_user_or_ip)
def manage_upload(area_id):
    if not getattr(current_user, 'is_admin', False):
        abort(403)
    area = FileArea.query.get_or_404(area_id)
    return _receive_web_upload(area, 'file_areas.manage_files')


# ---------------------------------------------------------------------------
# Smart upload — pick (or auto-detect) the target file area by tag
# ---------------------------------------------------------------------------

@file_areas_bp.route('/smart-upload', methods=['GET', 'POST'])
@login_required
@rate_limit('file_area_upload', limit=20, window=300, key_fn=_user_or_ip)
def smart_upload():
    try:
        authorize_upload(current_user)
    except UploadError as error:
        abort(error.status)
    areas = []
    for area in FileArea.query.filter_by(is_active=True).all():
        try:
            authorize_upload(current_user, area, check_password=False)
            areas.append(area)
        except UploadError:
            pass
    if request.method == 'POST':
        upload = request.files.get('file')
        manual_id = request.form.get('area_id', type=int)
        target = db.session.get(FileArea, manual_id) if manual_id else None
        if not manual_id and upload:
            name = (upload.filename or '').upper()
            target = next((a for a in areas if a.tag and (name.startswith(a.tag.upper() + '_')
                           or '[' + a.tag.upper() + ']' in name or '.' + a.tag.upper() + '.' in name)), None)
        if target is None:
            flash(translate('files.area.no_match', 'No matching file area — pick one manually.'), 'danger')
            return redirect(url_for('file_areas.smart_upload'))
        return _receive_web_upload(target, 'file_areas.view_area')
    return render_template('file_areas/smart_upload.html', areas=areas)
