"""SysOp review of private file-library contributions."""
from flask import Blueprint, render_template, redirect, url_for, flash, request, send_file, abort
from flask_login import login_required, current_user
from ..features.i18n import translate
from ..features.file_ingest import (approve_entry, reject_entry, withdraw_entry,
                                     _queue_path, UploadError)
from ..models import db, FileQueueEntry
from .access_control import require_admin_or_403 as _require_admin

queue_bp = Blueprint('file_queue', __name__, url_prefix='/admin/file-queue')


@queue_bp.route('/')
@login_required
def index():
    _require_admin()
    status = (request.args.get('status') or 'pending').lower()
    query = FileQueueEntry.query
    statuses = ('pending', 'approved', 'rejected', 'withdrawn')
    if status in statuses:
        query = query.filter_by(status=status)
    entries = query.order_by(FileQueueEntry.created_at.desc()).limit(200).all()
    counts = {s: FileQueueEntry.query.filter_by(status=s).count() for s in statuses}
    return render_template('admin/file_queue.html', entries=entries, status=status, counts=counts)


def _decision(entry_id, action):
    _require_admin()
    entry = FileQueueEntry.query.get_or_404(entry_id)
    try:
        action(entry, current_user)
    except UploadError as error:
        flash(translate(error.key, error.message), 'danger')
    except OSError:
        flash(translate('files.intake.failed', 'The file operation could not be completed.'), 'danger')
    else:
        flash(translate('file_queue.notice.updated', 'File review updated.'), 'success')
    return redirect(url_for('file_queue.index'))


@queue_bp.route('/<int:entry_id>/approve', methods=['POST'])
@login_required
def approve(entry_id):
    return _decision(entry_id, approve_entry)


@queue_bp.route('/<int:entry_id>/reject', methods=['POST'])
@login_required
def reject(entry_id):
    return _decision(entry_id, lambda entry, user: reject_entry(
        entry, user, (request.form.get('reason') or '').strip()))


@queue_bp.route('/<int:entry_id>/withdraw', methods=['POST'])
@login_required
def withdraw(entry_id):
    return _decision(entry_id, withdraw_entry)


@queue_bp.route('/<int:entry_id>/download')
@login_required
def download(entry_id):
    _require_admin()
    entry = FileQueueEntry.query.get_or_404(entry_id)
    if entry.status != 'pending':
        abort(404)
    try:
        path = _queue_path(entry.quarantine_path)
    except UploadError:
        abort(404)
    response = send_file(path, as_attachment=True, download_name=entry.filename,
                         mimetype='application/octet-stream')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store'
    return response


@queue_bp.route('/<int:entry_id>/delete', methods=['POST'])
@login_required
def delete(entry_id):
    _require_admin()
    entry = FileQueueEntry.query.get_or_404(entry_id)
    # Deleting history must never unlink a published binary.
    if entry.status == 'approved':
        flash('Withdraw the publication before deleting its review history.', 'warning')
        return redirect(url_for('file_queue.index'))
    if entry.status == 'pending':
        try:
            reject_entry(entry, current_user)
        except (UploadError, OSError):
            flash(translate('files.intake.failed', 'The file operation could not be completed.'), 'danger')
            return redirect(url_for('file_queue.index'))
    db.session.delete(entry)
    db.session.commit()
    flash(translate('file_queue.notice.deleted', 'Queue entry deleted.'), 'success')
    return redirect(url_for('file_queue.index'))
