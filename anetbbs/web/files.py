# anetbbs/web/files.py
"""
File gallery blueprint
"""
import os
from flask import Blueprint, render_template, redirect, url_for, flash, send_from_directory, abort, current_app, request, session as flask_session
from flask_login import login_required, current_user
from wtforms import TextAreaField, SubmitField, SelectField, PasswordField
from wtforms.validators import Optional
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired

from ..models import db, FileUpload, FileArea, FileQueueEntry, UserActivity, User
from ..features.i18n import translate
from ..features.access_control import evaluate_access
from .list_pagination import ListPagination
from ..features.file_ingest import (authorize_upload, submit_upload, UploadError,
                                     private_upload_path, withdraw_entry, withdraw_own_upload,
                                     _publication_lock)
from ..features.rate_limit import rate_limit, _user_or_ip

FILES_PER_PAGE = 50

files_bp = Blueprint('files', __name__, url_prefix='/files')


@files_bp.app_errorhandler(UploadError)
def library_operation_error(error):
    return (translate(error.key, error.message), error.status,
            {'Content-Type': 'text/plain; charset=utf-8'})


def _visible_to(user, area):
    """Is an upload scoped to this file area visible to this user?

    Real gap found in a full application-wide access-control audit:
    this gallery (FileUpload, optionally file_area_id-scoped) never
    consulted FileArea.min_access_level/is_sysop_only at all, unlike
    the equivalent, already-fixed _visible_to() in file_areas.py --
    a file uploaded into a sysop-only or VIP-gated area was still
    fully listed and directly downloadable by anyone. None (a
    top-level, unscoped upload) is always visible.
    """
    if getattr(user, 'is_authenticated', False) and getattr(user, 'access_flags', None) and user.access_flags.no_files:
        return False
    if area is None:
        return True
    if not area.is_active:
        return False
    return evaluate_access(user, area.min_access_level,
                           is_sysop_only=area.is_sysop_only,
                           bypass_admin=True)


class UploadForm(FlaskForm):
    file_area_id = SelectField('File Area', coerce=int, validators=[Optional()])
    description = TextAreaField('Description', validators=[Optional()])
    password = PasswordField('Area password (if required)', validators=[Optional()])
    file = FileField('File', validators=[FileRequired()])
    submit = SubmitField('Upload')


def allowed_file(filename):
    """Check if file extension is allowed"""
    allowed = current_app.config.get('ALLOWED_EXTENSIONS', {'png', 'jpg', 'jpeg', 'gif', 'webp', 'pdf', 'txt'})
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in allowed


@files_bp.route('/')
def list_files():
    """List all uploaded files"""
    # Real gap found in a security/performance audit: this had no
    # pagination at all, unlike the sibling file_areas.py blueprint,
    # which already fixed this exact "unbounded gallery listing"
    # pattern -- every visit rendered every visible upload row.
    # _visible_to() depends on the related FileArea's access-control
    # fields, which aren't easily expressed as a SQL WHERE clause, so
    # this mirrors file_areas.py's own established approach for a
    # post-filtered list: fetch, filter, then paginate the already-
    # filtered in-memory list with the same ListPagination helper.
    #
    # Real N+1 found in a security/performance audit: iterating without
    # eager-loading meant one extra SELECT against `users` per row (for
    # f.uploader in list.html) plus one against `file_areas` per row
    # (for u.file_area in _visible_to() above) -- both many-to-one, so
    # joinedload() folds each into the single FileUpload query via a JOIN.
    uploads = [u for u in FileUpload.query
              .options(db.joinedload(FileUpload.uploader),
                       db.joinedload(FileUpload.file_area))
              .order_by(FileUpload.created_at.desc()).all()
              if u.is_public and _visible_to(current_user, u.file_area)]
    page = request.args.get('page', 1, type=int)
    pagination = ListPagination(page, FILES_PER_PAGE, len(uploads))
    page_uploads = pagination.slice(uploads)
    return render_template('files/list.html', uploads=page_uploads, pagination=pagination)


@files_bp.route('/upload', methods=['GET', 'POST'])
@login_required
@rate_limit('file_area_upload', limit=20, window=300, key_fn=_user_or_ip)
def upload():
    try:
        authorize_upload(current_user)
    except UploadError as error:
        abort(error.status)
    form = UploadForm()
    areas = []
    for area in FileArea.query.filter_by(is_active=True).order_by(FileArea.name).all():
        try:
            authorize_upload(current_user, area, check_password=False)
            areas.append(area)
        except UploadError:
            pass
    form.file_area_id.choices = [(0, translate('files.top_level', '— Top-level (no area) —'))] + [
        (a.id, a.name or a.tag) for a in areas]
    chosen_area = None
    if request.method == 'POST' and request.form.get('file_area_id', type=int):
        chosen_area = db.session.get(FileArea, request.form.get('file_area_id', type=int))
        if chosen_area is None:
            abort(403)
        try:
            authorize_upload(current_user, chosen_area, password=request.form.get('password'))
        except UploadError as error:
            abort(error.status)
    if form.validate_on_submit():
        file = form.file.data
        if not file or not allowed_file(file.filename):
            flash(translate('files.type_not_allowed', 'File type not allowed.'), 'danger')
            return render_template('files/upload.html', form=form)
        try:
            result = submit_upload(file, current_user, chosen_area,
                                   description=(form.description.data or '').strip(),
                                   password=form.password.data)
        except UploadError as error:
            flash(translate(error.key, error.message), 'danger')
            return redirect(url_for('files.upload'))
        except OSError:
            current_app.logger.exception('Private file intake failed')
            flash(translate('files.intake.failed', 'The upload could not be saved.'), 'danger')
            return redirect(url_for('files.upload'))
        if result.pending:
            flash(translate('transfer.notice.pending', '{filename} uploaded — pending sysop approval.',
                            filename=result.entry.filename), 'info')
        else:
            duplicate = FileUpload.query.filter_by(
                file_area_id=result.upload.file_area_id,
                content_hash=result.upload.content_hash, is_public=True).filter(
                    FileUpload.id != result.upload.id).first()
            if duplicate is not None:
                flash(translate('files.duplicate_notice',
                    'Note: identical file already uploaded as "{filename}".',
                    filename=duplicate.original_filename), 'warning')
            flash(translate('files.upload_success', 'File uploaded successfully!'), 'success')
        return redirect(url_for('files.list_files'))
    return render_template('files/upload.html', form=form)


@files_bp.route('/download/<int:file_id>')
def download(file_id):
    """Download a file"""
    upload_obj = FileUpload.query.get_or_404(file_id)
    if not upload_obj.is_public or not _visible_to(current_user, upload_obj.file_area):
        abort(404 if not upload_obj.is_public else 403)
    parent = os.path.dirname(os.path.realpath(upload_obj.file_path))
    roots = {os.path.realpath(current_app.config.get('UPLOADS_DIR') or
                             os.path.join(current_app.config['DATA_DIR'], 'uploads'))}
    if upload_obj.file_area and upload_obj.file_area.storage_path:
        roots.add(os.path.realpath(upload_obj.file_area.storage_path))
    if parent not in roots or private_upload_path(upload_obj.file_path, parent):
        abort(404)
    with _publication_lock(parent):
        db.session.refresh(upload_obj)
        if upload_obj.file_area_id is not None:
            db.session.get(FileArea, upload_obj.file_area_id, populate_existing=True)
        if current_user.is_authenticated:
            db.session.get(User, current_user.id, populate_existing=True)
            db.session.expire(current_user._get_current_object(), ['access_flags'])
            if not current_user.is_active or current_user.is_locked:
                abort(403)
        return _download_locked(upload_obj)


def _download_locked(upload_obj):

    if not upload_obj.is_public:
        abort(404)
    if (current_user.is_authenticated and current_user.access_flags and current_user.access_flags.no_files):
        abort(403)
    if not _visible_to(current_user, upload_obj.file_area):
        abort(403)

    uploads_dir = current_app.config.get('UPLOADS_DIR', os.path.join(current_app.config['DATA_DIR'], 'uploads'))

    parent = os.path.dirname(os.path.realpath(upload_obj.file_path))
    allowed_dirs = {os.path.realpath(uploads_dir)}
    if upload_obj.file_area and upload_obj.file_area.storage_path:
        allowed_dirs.add(os.path.realpath(upload_obj.file_area.storage_path))
    if (parent not in allowed_dirs or private_upload_path(upload_obj.file_path)
            or os.path.basename(upload_obj.file_path) != upload_obj.filename
            or os.path.islink(upload_obj.file_path)):
        abort(404)

    # Daily download quota (FR: Firehawke, 2026-07-24) -- see
    # features/file_quota.py. Anonymous visitors (no login_required on
    # this route) have no user_id to attribute usage to, so check_quota/
    # consume_quota are no-ops for them -- same as today's unenforced
    # behavior, not a new gap this feature introduces.
    from ..features.file_quota import check_quota, consume_quota
    ok, quota_msg = check_quota(current_user, upload_obj.file_size or 0)
    if not ok:
        flash(quota_msg, 'danger')
        return redirect(url_for('files.list_files'))

    # Increment download count
    upload_obj.download_count = (upload_obj.download_count or 0) + 1
    # Real gap found live (2026-09-29, building anetbbs-monitor's stats
    # panel): 'file_download' is listed in UserActivity's own docstring
    # as a common activity_type value but was never actually written
    # anywhere -- download_count above is a lifetime cumulative counter
    # with no per-event timestamped row, so there was no way to compute
    # a real "downloads today" number. This is the only new write needed
    # to make that field live up to its own documented convention.
    #
    # A second real gap found live (broader logging audit, 2026-10-26):
    # this originally left out caller_log_id, so the row was written
    # (stats counts were right) but never showed up in the admin
    # caller-log drill-down -- same correlation auth.py's own
    # _log_activity() always sets, via the same flask_session-stashed id.
    # None for an anonymous download (no login_required on this route),
    # same as user_id above.
    db.session.add(UserActivity(
        user_id=(current_user.id if current_user.is_authenticated else None),
        activity_type='file_download',
        details=f'file_upload_id={upload_obj.id}: {upload_obj.original_filename}',
        service='web', ip_address=request.remote_addr,
        caller_log_id=flask_session.get('caller_log_id')))
    db.session.commit()
    consume_quota(current_user, upload_obj.file_size or 0)

    return send_from_directory(
        parent,
        upload_obj.filename,
        as_attachment=True,
        download_name=upload_obj.original_filename
    )


@files_bp.route('/delete/<int:file_id>', methods=['POST'])
@login_required
def delete_file(file_id):
    """Delete a file"""
    upload_obj = FileUpload.query.get_or_404(file_id)

    if upload_obj.uploader_id != current_user.id and not current_user.is_admin:
        abort(403)

    review = FileQueueEntry.query.filter_by(published_upload_id=upload_obj.id).first()
    if review is not None:
        if not current_user.is_admin:
            abort(403)
        if review.status == 'approved':
            try:
                withdraw_entry(review, current_user)
            except UploadError as error:
                flash(translate(error.key, error.message), 'danger')
        return redirect(url_for('files.list_files'))
    uploads_dir = current_app.config.get('UPLOADS_DIR', os.path.join(current_app.config['DATA_DIR'], 'uploads'))
    filepath = upload_obj.file_path
    allowed_dirs = {os.path.realpath(uploads_dir)}
    if upload_obj.file_area and upload_obj.file_area.storage_path:
        allowed_dirs.add(os.path.realpath(upload_obj.file_area.storage_path))
    if os.path.dirname(os.path.realpath(filepath)) not in allowed_dirs or private_upload_path(filepath) or os.path.islink(filepath):
        abort(404)

    try:
        withdraw_own_upload(upload_obj, current_user)
    except UploadError as error:
        abort(error.status)
    except OSError:
        current_app.logger.exception('File withdrawal failed')
        flash(translate('files.intake.failed', 'The file operation could not be completed.'), 'danger')
        return redirect(url_for('files.list_files'))

    flash(translate('files.deleted', 'File deleted.'), 'success')
    return redirect(url_for('files.list_files'))
