"""One private intake and publication policy for the file library.

Pending files have only a FileQueueEntry, never a public FileUpload or an
area-directory entry. A published FileUpload describes the same binary the
area browser serves. Callers must already have a Flask application context.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import mimetypes
import os
import shutil
import tempfile
import uuid

from flask import current_app
from werkzeug.utils import secure_filename

from ..models import db, FileArea, FileQueueEntry, FileUpload, User, UserActivity
from .access_control import evaluate_access
from .file_lock import lock_exclusive, unlock
from .file_publication_journal import (
    begin_journal, unfinished_journal, end_journal, _fsync_directory,
)


class UploadError(Exception):
    def __init__(self, message, key='files.intake.failed', status=400):
        super().__init__(message)
        self.message, self.key, self.status = message, key, status
        self.code = status


@dataclass
class IngestResult:
    pending: bool
    upload: object = None
    entry: object = None


def _enabled(key, default=False):
    return str(current_app.config.get(key, default)).lower() in ('true', '1', 'yes')


def _user(user):
    uid = user.get('id') if isinstance(user, dict) else getattr(user, 'id', None)
    return db.session.get(User, uid, populate_existing=True) if uid is not None else None


def authorize_upload(user, area=None, *, password=None, check_password=True):
    """Check current account and area policy before any storage write."""
    if not _enabled('FILE_UPLOADS_ENABLED', True):
        raise UploadError('File uploads are disabled.', 'files.intake.disabled', 404)
    user = _user(user)
    if user is None or not user.is_active or user.is_locked:
        raise UploadError('This account cannot upload files.', 'files.intake.forbidden', 403)
    if (_enabled('REGISTRATION_REQUIRE_VERIFIED_EMAIL') and
            not user.is_verified):
        raise UploadError('Confirm your email before uploading.', 'files.intake.unverified', 403)
    if user.access_flags and user.access_flags.no_files:
        raise UploadError('File access is suspended for this account.', 'files.intake.suspended', 403)
    level = int(current_app.config.get('FILE_UPLOAD_MIN_ACCESS_LEVEL', 0))
    if not evaluate_access(user, level):
        raise UploadError('This account cannot upload files.', 'files.intake.forbidden', 403)
    if area is None:
        return
    area = db.session.get(FileArea, area.id, populate_existing=True)
    if area is None or not area.is_active:
        raise UploadError('That file area is unavailable.', 'files.intake.area_unavailable', 403)
    write_level = area.min_write_level
    if write_level is None:
        write_level = area.min_access_level
    if (not evaluate_access(user, area.min_access_level, is_sysop_only=area.is_sysop_only)
            or not evaluate_access(user, write_level, is_sysop_only=area.is_sysop_only)):
        raise UploadError('You cannot upload to this file area.', 'files.intake.area_forbidden', 403)
    permission = (area.upload_permission or 'users').lower()
    if permission not in ('users', 'sysop') or (permission == 'sysop' and not user.is_admin):
        raise UploadError('Uploads to this file area are not permitted.', 'files.intake.area_forbidden', 403)
    if not area.storage_path:
        raise UploadError('This file area has no storage path.', 'files.intake.storage_missing')
    if check_password and area.password and not hmac.compare_digest(
            str(password or '').encode('utf-8'), area.password.encode('utf-8')):
        raise UploadError('Incorrect area password.', 'files.area.incorrect_password', 403)


def _qdir():
    return os.path.realpath(os.path.join(current_app.config['DATA_DIR'], 'file-queue'))


def _overlap(a, b):
    try:
        return os.path.commonpath((a, b)) in (a, b)
    except ValueError:
        return False


def _private_directory():
    path = _qdir()
    public = [a.storage_path for a in FileArea.query.all() if a.storage_path]
    public.append(current_app.config.get('UPLOADS_DIR') or
                  os.path.join(current_app.config['DATA_DIR'], 'uploads'))
    if any(_overlap(path, os.path.realpath(p)) for p in public):
        raise UploadError('Quarantine must be separate from public storage.',
                          'files.intake.private_storage')
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.name == 'posix':
        os.chmod(path, 0o700)
    return path


def private_upload_path(path, public_root=None):
    """Recognize quarantine and hidden intake files on alternate read paths."""
    real = os.path.realpath(path)
    try:
        in_queue = os.path.commonpath((real, _qdir())) == _qdir()
    except ValueError:
        in_queue = False
    if in_queue or os.path.basename(real).startswith('.'):
        return True
    if public_root is not None:
        root = os.path.realpath(public_root)
        try:
            if os.path.commonpath((root, real)) != root:
                return True
        except ValueError:
            return True
        # Ignore hidden installation prefixes, but never serve a hidden
        # descendant such as .thumbs through the raw file/share routes.
        relative = os.path.relpath(real, root)
        return any(part.startswith('.') for part in relative.split(os.sep))
    return False


def _queue_path(path):
    # Never unlink an arbitrary database path, symlink, or published file.
    if (not path or os.path.islink(path) or
            os.path.dirname(os.path.realpath(path)) != _qdir()):
        raise UploadError('Invalid private upload path.', 'files.intake.invalid_private_path')
    return path


def _max_size():
    return int(current_app.config.get('UPLOAD_MAX_SIZE', 100 * 1024 * 1024))


def _stage(upload, name):
    stream = upload.stream
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    if size > _max_size():
        raise UploadError('File too large.', 'files.intake.too_large', 413)
    fd, path = tempfile.mkstemp(prefix='.intake-', suffix='-' + name,
                                dir=_private_directory())
    try:
        total = 0
        with open(fd, 'wb', closefd=True) as output:
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _max_size():
                    raise UploadError('File too large.', 'files.intake.too_large', 413)
                output.write(chunk)
        return path
    except BaseException:
        if os.path.exists(path):
            os.unlink(path)
        raise


def _validate_content(path):
    from .virus_scan import scan_path, scan_result_allows_publish
    from .archive_meta import test_archive_integrity
    if not os.path.isfile(path) or os.path.getsize(path) > _max_size():
        raise UploadError('File exceeds the upload size limit or is missing.', 'files.intake.size_or_missing')
    try:
        result = scan_path(path)
    except Exception as error:
        raise UploadError('The file could not be scanned. It has not been published.',
                          'files.intake.scan_unchecked') from error
    # Every publication, including direct SysOp uploads, needs a completed
    # clean scan. Queuing a private submission does not need a scanner.
    if not scan_result_allows_publish(result):
        key = 'files.intake.infected' if getattr(result, 'infected', False) else 'files.intake.scan_unchecked'
        raise UploadError('The file did not pass the virus scan. It has not been published.', key)
    try:
        archive = test_archive_integrity(path)
    except Exception as error:
        raise UploadError('Archive validation failed.', 'files.intake.archive_failed') from error
    if not archive.ok:
        raise UploadError('Upload rejected: corrupt archive.', 'files.intake.archive_failed')


@contextmanager
def _private_lock(identity):
    path = os.path.join(_private_directory(), identity + '.lock')
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        lock_exclusive(fd)
        try:
            yield
        finally:
            unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def _publication_lock(directory):
    identity = hashlib.sha256(os.path.normcase(os.path.realpath(directory)).encode()).hexdigest()
    with _private_lock('.publish-' + identity):
        if unfinished_journal(_qdir(), directory):
            raise UploadError('This file area needs recovery before it can be used.',
                              'files.intake.recovery_needed', 503)
        yield


def _finish_publication(directory):
    try:
        end_journal(_qdir(), directory)
    except OSError:
        # The committed/rolled-back database must not be undone by cleanup.
        # An unresolved journal keeps every library reader closed instead.
        current_app.logger.exception('Publication journal retained; file area requires recovery')


def _review_lock(entry):
    return _private_lock('.review-' + str(int(entry.id)))


def _target_directory(area):
    return os.path.realpath(area.storage_path if area else
        current_app.config.get('UPLOADS_DIR') or os.path.join(current_app.config['DATA_DIR'], 'uploads'))


def _publish(path, name, user, area, description, entry=None, *, reviewer=None):
    authorize_upload(user, area, check_password=False)
    directory = _target_directory(area)
    with _publication_lock(directory):
        authorize_upload(user, area, check_password=False)
        if _target_directory(area) != directory:
            raise UploadError('The file area changed; retry the upload.', 'files.intake.area_unavailable', 409)
        if entry is not None:
            db.session.refresh(entry)
            if entry.status != 'pending':
                raise UploadError('Entry already reviewed.', 'file_queue.notice.already_reviewed', 409)
            actor = _reviewer(reviewer)
            entry.reviewed_by_id, entry.reviewed_at = actor.id, datetime.utcnow()
        return _publish_locked(path, name, user, area, description, entry)


def _cancel_distribution(record, public_path):
    from ..models import HatchQueue, SharedFileLink
    for hatch in HatchQueue.query.filter(
            HatchQueue.binary_path == public_path,
            HatchQueue.status.in_(('pending', 'failed'))).all():
        hatch.status = 'cancelled'
    if record.file_area_id is not None:
        SharedFileLink.query.filter_by(file_area_id=record.file_area_id,
            filename=record.filename).update({'is_revoked': True})


def _invalidate_thumbnail(area, name):
    if area is None or not area.storage_path:
        return
    root = os.path.realpath(area.storage_path)
    directory = os.path.join(root, '.thumbs')
    if os.path.islink(directory):
        raise UploadError('Invalid thumbnail storage path.', 'files.intake.invalid_private_path')
    path = os.path.join(directory, os.path.basename(name) + '.png')
    if os.path.dirname(os.path.realpath(path)) != directory:
        raise UploadError('Invalid thumbnail storage path.', 'files.intake.invalid_private_path')
    if os.path.lexists(path):
        os.unlink(path)


def _invalidate_listing(area):
    if area is not None:
        # Keep the upstream NAS cache implementation and its generations.
        # Call synchronously while the publication lock/journal still guard
        # the filesystem and database decision; do not defer to bookkeeping.
        from ..web.file_areas import _invalidate_listing as invalidate
        invalidate(area)


def _copy_file_durable(source, destination):
    # destination may be an exclusively created descriptor or a private path.
    # Open it first so a source-open failure still closes that descriptor.
    with open(destination, 'wb') as output, open(source, 'rb') as input_file:
        shutil.copyfileobj(input_file, output)
        output.flush()
        os.fsync(output.fileno())


def _restore_public_file(private, destination):
    """Restore across filesystems without exposing a partial public binary.

    The private backup remains intact until the caller confirms restoration.
    An error leaves its publication journal in place for explicit recovery.
    """
    directory = os.path.dirname(destination)
    descriptor, hidden = tempfile.mkstemp(prefix='.restore-', dir=directory)
    try:
        _copy_file_durable(private, descriptor)
        os.replace(hidden, destination)
        _fsync_directory(directory)
    finally:
        if os.path.exists(hidden):
            os.unlink(hidden)


def _publish_locked(path, name, user, area, description, entry=None):
    directory = _target_directory(area)
    os.makedirs(directory, exist_ok=True)
    actual_name = name if area else uuid.uuid4().hex + os.path.splitext(name)[1]
    dest = os.path.join(directory, actual_name)
    fd, hidden = tempfile.mkstemp(prefix='.upload-', dir=directory)
    published, backup, new_identity = False, None, None
    journal_started = False
    retain_backup = False
    try:
        _copy_file_durable(path, fd)
        new_stat = os.stat(hidden)
        new_identity = (new_stat.st_dev, new_stat.st_ino)
        existing = FileUpload.query.filter_by(file_path=dest).all()
        retain_backup = bool(existing)
        if os.path.lexists(dest):
            # Preserve the existing SysOp replacement capability, but only
            # after validation. Every older version and its attribution remain
            # private, and rollback can restore the trusted original.
            if entry is not None or not user.is_admin or os.path.islink(dest) or not os.path.isfile(dest):
                raise UploadError('A file with this name already exists. Rename your contribution.',
                                  'files.intake.collision', 409)
            _invalidate_thumbnail(area, actual_name)
            backup_fd, backup = tempfile.mkstemp(prefix='.replaced-', dir=_private_directory())
            os.close(backup_fd)
            _copy_file_durable(dest, backup)
            begin_journal(_qdir(), directory, {'operation': 'replace', 'filename': actual_name})
            journal_started = True
            for previous in existing:
                _cancel_distribution(previous, dest)
                previous.is_public, previous.file_path = False, backup
                old_review = FileQueueEntry.query.filter_by(published_upload_id=previous.id).first()
                if old_review is not None:
                    old_review.status, old_review.reviewed_by_id = 'withdrawn', user.id
                    old_review.reviewed_at = datetime.utcnow()
            os.replace(hidden, dest)
        else:
            if existing:
                raise UploadError('A file record already uses this path.', 'files.intake.collision', 409)
            _invalidate_thumbnail(area, actual_name)
            begin_journal(_qdir(), directory, {'operation': 'publish', 'filename': actual_name})
            journal_started = True
            # Atomic, complete and exclusive. Unsupported hard-link filesystems
            # fail closed rather than expose a partial destination.
            try:
                os.link(hidden, dest)
            except FileExistsError as error:
                raise UploadError('A file with this name already exists. Rename your contribution.',
                                  'files.intake.collision', 409) from error
        published = True
        _fsync_directory(directory)
        with open(path, 'rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        record = FileUpload(uploader_id=user.id, filename=actual_name,
                            original_filename=name, file_path=dest,
                            file_size=os.path.getsize(path),
                            mime_type=mimetypes.guess_type(name)[0] or 'application/octet-stream',
                            description=description, file_area_id=area.id if area else None,
                            content_hash=digest, is_public=True)
        db.session.add(record)
        db.session.flush()
        db.session.add(UserActivity(user_id=user.id, activity_type='file_upload',
                                    details=f'file_upload_id={record.id}', service='files'))
        if entry is not None:
            entry.published_upload_id, entry.status = record.id, 'approved'
            db.session.add(UserActivity(user_id=entry.reviewed_by_id, activity_type='file_review',
                                        details=f'file_queue_id={entry.id}: approved', service='files'))
        _invalidate_listing(area)
        db.session.commit()
    except BaseException:
        db.session.rollback()
        restored = not published
        if published and os.path.exists(dest):
            stat = os.stat(dest, follow_symlinks=False)
            if (stat.st_dev, stat.st_ino) == new_identity:
                if backup is not None:
                    _restore_public_file(backup, dest)
                    os.unlink(backup)
                    backup = None
                else:
                    os.unlink(dest)
                restored = True
        if published and not os.path.exists(dest) and backup is not None:
            _restore_public_file(backup, dest)
            os.unlink(backup)
            backup = None
            restored = True
        if published and not os.path.exists(dest) and backup is None:
            restored = True
        if not published and backup is not None and os.path.exists(backup):
            os.unlink(backup)
        if journal_started and restored:
            _fsync_directory(directory)
            _finish_publication(directory)
        raise
    finally:
        if os.path.exists(hidden):
            try:
                os.unlink(hidden)
            except OSError:
                current_app.logger.exception('Could not remove hidden publication staging')
    if journal_started:
        _finish_publication(directory)
    if backup is not None and not retain_backup:
        # A legacy untracked file has no publication history. Once the
        # explicit SysOp replacement commits, its rollback copy is temporary.
        try:
            os.unlink(backup)
        except OSError:
            current_app.logger.exception('Could not remove private replacement rollback copy')
    try:
        os.unlink(_queue_path(path))
    except OSError:
        current_app.logger.exception('Could not remove committed private intake')
    return record


def _after_publish(record, area, *, is_crash=False, is_hold=False):
    if area is None:
        return
    # Validation and the publication transaction have completed. Cache,
    # ratio and network bookkeeping must not turn a committed upload into
    # a reported failure; hatching is never called before that boundary.
    try:
        with _publication_lock(_target_directory(area)):
            db.session.refresh(record)
            if not record.is_public:
                return
            _after_publish_locked(record, area, is_crash=is_crash, is_hold=is_hold)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Post-publication library bookkeeping failed')


def _after_publish_locked(record, area, *, is_crash=False, is_hold=False):
    try:
        from ..web.file_areas import (_check_and_record_dupe, _hatch_if_network_area,
                                     _update_json_sidecar, _desc_cache_path, _bump_file_ratio)
        from ..models import FileRatio
        _check_and_record_dupe(area, record.file_path, record.filename)
        if record.description:
            stat = os.stat(record.file_path)
            def update(cache):
                cache[record.filename] = {'mtime': int(stat.st_mtime), 'size': stat.st_size,
                                          'description': record.description}
                return cache
            _update_json_sidecar(_desc_cache_path(area), update)
        try:
            _bump_file_ratio(record.uploader_id, bytes_col=FileRatio.bytes_uploaded,
                            files_col=FileRatio.files_uploaded, bytes_delta=record.file_size)
        except Exception:
            db.session.rollback()
            current_app.logger.exception('file upload ratio-counter bump crashed')
        _hatch_if_network_area(area, record.file_path, record.filename, record.description,
                              is_crash=is_crash, is_hold=is_hold)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Post-publication library bookkeeping failed')


def _description(path, text):
    if text:
        return text
    from .archive_meta import extract_archive_description
    try:
        return extract_archive_description(path) or ''
    except Exception:
        current_app.logger.exception('Archive description extraction failed')
        return ''


def submit_upload(upload, user, area=None, *, description='', password=None,
                  is_crash=False, is_hold=False):
    authorize_upload(user, area, password=password)
    name = secure_filename(upload.filename or '')
    if not name or name.startswith('.'):
        raise UploadError('Invalid filename.', 'files.area.invalid_filename')
    path = _stage(upload, name)
    try:
        authorize_upload(user, area, password=password)
        actor = _user(user)
        if _enabled('FILE_MOD_QUEUE_ENABLED') and not actor.is_admin:
            entry = FileQueueEntry(file_area_id=area.id if area else None,
                                   user_id=actor.id, filename=name, quarantine_path=path,
                                   description=description or None, size_bytes=os.path.getsize(path),
                                   status='pending')
            db.session.add(entry)
            db.session.flush()
            db.session.add(UserActivity(user_id=actor.id, activity_type='file_submission',
                                        details=f'file_queue_id={entry.id}: pending', service='files'))
            db.session.commit()
            return IngestResult(True, entry=entry)
        _validate_content(path)
        authorize_upload(user, area, password=password)
        record = _publish(path, name, actor, area, _description(path, description))
        _after_publish(record, area, is_crash=is_crash, is_hold=is_hold)
        return IngestResult(False, upload=record)
    except BaseException:
        db.session.rollback()
        if os.path.exists(path):
            os.unlink(_queue_path(path))
        raise


def _reviewer(user):
    actor = _user(user)
    if actor is None or not actor.is_admin or not actor.is_active or actor.is_locked:
        raise UploadError('SysOp access is required.', 'files.intake.sysop_required', 403)
    return actor


def approve_entry(entry, reviewer):
    _reviewer(reviewer)
    authorize_upload(entry.user, entry.file_area, check_password=False)
    with _review_lock(entry):
        return _approve_entry_locked(entry, reviewer)


def _approve_entry_locked(entry, reviewer):
    actor = _reviewer(reviewer)
    db.session.refresh(entry)
    if entry.status != 'pending':
        raise UploadError('Entry already reviewed.', 'file_queue.notice.already_reviewed', 409)
    area = db.session.get(FileArea, entry.file_area_id) if entry.file_area_id is not None else None
    if entry.file_area_id is not None and area is None:
        raise UploadError('That file area is unavailable.', 'files.intake.area_unavailable', 403)
    authorize_upload(entry.user, area, check_password=False)
    path = _queue_path(entry.quarantine_path)
    _validate_content(path)
    authorize_upload(entry.user, area, check_password=False)
    record = _publish(path, secure_filename(entry.filename), entry.user, area,
                      _description(path, entry.description or ''), entry, reviewer=actor)
    _after_publish(record, area)
    return record


def reject_entry(entry, reviewer, reason=''):
    _reviewer(reviewer)
    with _review_lock(entry):
        return _reject_entry_locked(entry, reviewer, reason)


def _reject_entry_locked(entry, reviewer, reason=''):
    actor = _reviewer(reviewer)
    db.session.refresh(entry)
    if entry.status != 'pending':
        raise UploadError('Entry already reviewed.', 'file_queue.notice.already_reviewed', 409)
    path = _queue_path(entry.quarantine_path)
    entry.status, entry.rejection_reason = 'rejected', reason.strip() or None
    entry.reviewed_by_id, entry.reviewed_at = actor.id, datetime.utcnow()
    db.session.add(UserActivity(user_id=actor.id, activity_type='file_review',
                                details=f'file_queue_id={entry.id}: rejected', service='files'))
    try:
        db.session.commit()
    except BaseException:
        db.session.rollback()
        raise
    # A failed database decision must leave a retryable pending payload.
    # If cleanup fails after commit, retain it privately and report it in
    # the operational log rather than pretend the decision was rolled back.
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        current_app.logger.exception('Could not remove rejected private intake')


def withdraw_upload(record, reviewer, entry=None):
    actor = _reviewer(reviewer)
    return _withdraw_upload(record, actor, entry)


def withdraw_own_upload(record, user):
    """Preserve the legacy owner's delete permission without dangling shares.

    A reviewed publication still requires a SysOp decision. Withdrawal
    retains its metadata/author privately instead of erasing its history.
    """
    actor = _user(user)
    if actor is None or not actor.is_active or actor.is_locked:
        raise UploadError('This account cannot remove files.', 'files.intake.forbidden', 403)
    if not actor.is_admin:
        if record.uploader_id != actor.id or FileQueueEntry.query.filter_by(
                published_upload_id=record.id).first() is not None:
            raise UploadError('SysOp access is required.', 'files.intake.sysop_required', 403)
    return _withdraw_upload(record, actor)


def _withdraw_upload(record, actor, entry=None):
    source = os.path.abspath(record.file_path)
    directory = os.path.dirname(os.path.realpath(source))
    allowed = {_target_directory(None), _target_directory(record.file_area)}
    if (directory not in allowed or os.path.islink(source) or
            os.path.basename(source) != record.filename or private_upload_path(source)):
        raise UploadError('Invalid published file path.', 'files.intake.invalid_private_path')
    with _publication_lock(directory):
        db.session.refresh(record)
        if not record.is_public:
            raise UploadError('This publication is already withdrawn.', 'files.intake.not_published', 409)
        if os.path.islink(source) or os.path.realpath(source) != os.path.realpath(record.file_path):
            raise UploadError('Invalid published file path.', 'files.intake.invalid_private_path')
        if entry is None:
            entry = FileQueueEntry.query.filter_by(published_upload_id=record.id).first()
        _invalidate_thumbnail(record.file_area, record.filename)
        fd, private = tempfile.mkstemp(prefix='.withdrawn-', dir=_private_directory())
        os.close(fd)
        original = os.stat(source)
        journal_started = False
        try:
            _copy_file_durable(source, private)
            begin_journal(_qdir(), directory, {'operation': 'withdraw', 'filename': record.filename})
            journal_started = True
            os.unlink(source)
            _fsync_directory(directory)
            record.is_public, record.file_path = False, private
            if entry is not None:
                entry.status, entry.reviewed_by_id, entry.reviewed_at = 'withdrawn', actor.id, datetime.utcnow()
            _cancel_distribution(record, source)
            db.session.add(UserActivity(user_id=actor.id, activity_type='file_review',
                                        details=f'file_upload_id={record.id}: withdrawn', service='files'))
            _invalidate_listing(record.file_area)
            db.session.commit()
        except BaseException:
            db.session.rollback()
            restored = False
            if not os.path.exists(source) and os.path.isfile(private):
                try:
                    _restore_public_file(private, source)
                    restored = True
                except OSError:
                    current_app.logger.exception('Could not restore failed withdrawal; private copy retained')
            if not restored and os.path.isfile(source):
                remaining = os.stat(source, follow_symlinks=False)
                restored = (remaining.st_dev, remaining.st_ino) == (original.st_dev, original.st_ino)
            if restored and os.path.exists(private):
                try:
                    os.unlink(private)
                except OSError:
                    current_app.logger.exception('Could not remove failed withdrawal private copy')
            if journal_started and restored:
                _finish_publication(directory)
            raise
        else:
            if journal_started:
                _finish_publication(directory)
    return record


def withdraw_entry(entry, reviewer):
    _reviewer(reviewer)
    with _review_lock(entry):
        return _withdraw_entry_locked(entry, reviewer)


def _withdraw_entry_locked(entry, reviewer):
    _reviewer(reviewer)
    db.session.refresh(entry)
    if entry.status != 'approved' or not entry.published_upload:
        raise UploadError('No linked publication to withdraw.', 'files.intake.not_published', 409)
    return withdraw_upload(entry.published_upload, reviewer, entry)
