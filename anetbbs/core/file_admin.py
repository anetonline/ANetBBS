"""File-area administration shared by the web admin and the command-line
tools (anetbbs-cfg's File Areas section, anetbbs-admin): the upload
review queue, download quota tiers, file-echo subscriptions, the inbound
TIC and outbound hatch logs, and the bulk virus scan.

Must be called inside a Flask app context with ``db`` bound.
"""
import os
from datetime import datetime, timedelta

from ..models import (db, FileArea, FileQueueEntry, FileQuotaTier, FileEchoSubscription,
                      TicFile, HatchQueue)


class FileAdminError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


# ---------------------------------------------------------------- upload review queue

QUEUE_STATUSES = ('pending', 'approved', 'rejected', 'withdrawn')


def queue_entries(status='pending', limit=200):
    q = FileQueueEntry.query
    if status in QUEUE_STATUSES:
        q = q.filter_by(status=status)
    return q.order_by(FileQueueEntry.created_at.desc()).limit(limit).all()


def queue_counts():
    return {s: FileQueueEntry.query.filter_by(status=s).count() for s in QUEUE_STATUSES}


def _review(fn, entry, reviewer, *args):
    from ..features.file_ingest import UploadError
    try:
        return fn(entry, reviewer, *args)
    except UploadError as exc:
        db.session.rollback()
        raise FileAdminError(exc.message)
    except OSError:
        db.session.rollback()
        raise FileAdminError('The file operation could not be completed.')


def approve_upload(entry, reviewer):
    from ..features.file_ingest import approve_entry
    return _review(approve_entry, entry, reviewer)


def reject_upload(entry, reviewer, reason=''):
    from ..features.file_ingest import reject_entry
    return _review(reject_entry, entry, reviewer, (reason or '').strip())


def withdraw_upload(entry, reviewer):
    from ..features.file_ingest import withdraw_entry
    return _review(withdraw_entry, entry, reviewer)


def delete_queue_entry(entry, reviewer):
    """Delete review history. A published file must be withdrawn first; a
    pending one is rejected (its quarantined copy removed) first."""
    if entry.status == 'approved':
        raise FileAdminError('Withdraw the publication before deleting its review history.')
    if entry.status == 'pending':
        reject_upload(entry, reviewer)
    db.session.delete(entry)
    db.session.commit()


# ---------------------------------------------------------------- download quotas

def list_quota_tiers():
    return FileQuotaTier.query.order_by(FileQuotaTier.min_access_level.desc()).all()


def add_quota_tier(min_access_level, quota_mb):
    try:
        level, mb = int(min_access_level), float(quota_mb)
    except (TypeError, ValueError):
        raise FileAdminError('Enter a valid access level and quota.')
    if mb <= 0:
        raise FileAdminError('Enter a valid access level and quota.')
    if FileQuotaTier.query.filter_by(min_access_level=level).first():
        raise FileAdminError(f'A tier for access level {level} already exists.')
    t = FileQuotaTier(min_access_level=level, daily_quota_bytes=int(mb * 1024 * 1024))
    db.session.add(t)
    db.session.commit()
    return t


# ---------------------------------------------------------------- file-echo subscriptions

def list_file_echo_subs(peer=None):
    q = (FileEchoSubscription.query
         .join(FileArea, FileArea.id == FileEchoSubscription.file_area_id))
    if peer:
        q = q.filter(FileEchoSubscription.peer_address == peer)
    return q.order_by(FileArea.tag, FileEchoSubscription.peer_address).all()


def add_file_echo_sub(area_tag_or_id, peer):
    from ..echomail.routing import parse_address
    peer = (peer or '').strip()
    key = str(area_tag_or_id or '').strip()
    area = None
    if key.isdigit():
        area = db.session.get(FileArea, int(key))
    if area is None and key:
        area = FileArea.query.filter(db.func.upper(FileArea.tag) == key.upper()).first()
    if area is None or not parse_address(peer):
        raise FileAdminError('Provide a file area and a valid FTN peer address.')
    if FileEchoSubscription.query.filter_by(file_area_id=area.id, peer_address=peer).first():
        raise FileAdminError('Subscription already exists.')
    sub = FileEchoSubscription(file_area_id=area.id, peer_address=peer, is_active=True)
    db.session.add(sub)
    db.session.commit()
    return sub


# ---------------------------------------------------------------- TIC / hatch

def inbound_dir(app=None):
    from flask import current_app
    app = app or current_app
    return (os.environ.get('BINKP_INBOUND_DIR')
            or os.path.join(app.config.get('DATA_DIR', 'data'), 'binkp', 'inbound'))


def tic_log(limit=200, status=None):
    q = TicFile.query
    if status:
        q = q.filter_by(status=status)
    return q.order_by(TicFile.received_at.desc()).limit(limit).all()


def rescan_tics():
    """Process any unprocessed .tic files in the inbound directory now.
    Returns (inbound_dir, number processed)."""
    from ..echomail.tic import scan_inbound
    d = inbound_dir()
    if not os.path.isdir(d):
        raise FileAdminError(f'Inbound directory does not exist: {d}')
    return d, scan_inbound(d)


def clear_processed_tics(days=30, log=None):
    """Delete files in inbound/processed/ older than ``days`` (at least 1).
    Returns (processed_dir, files deleted, bytes freed); processed_dir is
    None when there is no such directory."""
    try:
        days = max(1, int(days))
    except (TypeError, ValueError):
        days = 30
    processed_dir = os.path.join(inbound_dir(), 'processed')
    if not os.path.isdir(processed_dir):
        return None, 0, 0
    cutoff = datetime.utcnow() - timedelta(days=days)
    deleted = freed = 0
    for name in os.listdir(processed_dir):
        path = os.path.join(processed_dir, name)
        try:
            if not os.path.isfile(path):
                continue
            if datetime.utcfromtimestamp(os.stat(path).st_mtime) < cutoff:
                size = os.path.getsize(path)
                os.remove(path)
                deleted += 1
                freed += size
        except OSError as exc:
            if log is not None:
                log.warning('Failed to remove %s: %s', path, exc)
    return processed_dir, deleted, freed


HATCH_STATUSES = ('pending', 'sent', 'failed')


def hatch_log(status=None, limit=200):
    q = HatchQueue.query
    if status in HATCH_STATUSES:
        q = q.filter_by(status=status)
    return q.order_by(HatchQueue.queued_at.desc()).limit(limit).all()


# ---------------------------------------------------------------- virus scan

def virus_scan_all(progress=None):
    """Scan every file in every active file area. Infected files are renamed
    with a .infected suffix so they can't be downloaded but can still be
    inspected. Returns (results, quarantined) where results is a list of
    dicts: area, file, infected, sig, msg."""
    from ..features.virus_scan import scan_path
    results = []
    areas = FileArea.query.filter_by(is_active=True).all()
    for area in areas:
        if not area.storage_path or not os.path.isdir(area.storage_path):
            continue
        for fname in os.listdir(area.storage_path):
            if fname.startswith('.'):
                continue
            full = os.path.join(area.storage_path, fname)
            if not os.path.isfile(full):
                continue
            if progress is not None:
                progress(area.tag, fname)
            r = scan_path(full)
            results.append({'area': area.tag, 'file': fname, 'infected': r.infected,
                            'sig': r.signature, 'msg': r.message, 'path': full})
    quarantined = 0
    for r in results:
        if not r['infected']:
            continue
        try:
            if os.path.isfile(r['path']):
                os.rename(r['path'], r['path'] + '.infected')
                quarantined += 1
        except OSError:
            pass
    return results, quarantined
