"""Echomail administration shared by the web admin
(anetbbs/web/echomail_admin.py) and the command-line tools (anetbbs-cfg's
Echomail section, anetbbs-admin): network polls and connection tests,
AreaFix requests, bulk area changes and imports, the bad-area log,
unclaimed netmail, the private-message ownership review, AKAs and FREQ
requests.

Needs a Flask app context. Refused requests raise EchomailOpError with a
message for the sysop.
"""
import datetime
import re

from ..models import (db, EchomailNetwork, EchoArea, EchomailMessage, BadAreaLog, UserAka,
                      FreqRequest, User)


class EchomailOpError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


# ---------------------------------------------------------------- polls and tests

def poll_network(app, network):
    """Poll a network's hub now (synchronous)."""
    from ..echomail.poller import poll_network_now
    return poll_network_now(app, network.id)


def test_network_connection(network):
    """Check that a network's hub answers. BinkP: a TCP connect. QWK over
    FTP: log in and list the likely packet directories so the sysop sees
    the hub's real layout. QWK over HTTP: fetch the hub's root page.
    Returns (ok, message)."""
    try:
        if network.network_type == 'binkp':
            import socket
            s = socket.create_connection((network.binkp_host, network.binkp_port or 24554),
                                         timeout=10)
            s.close()
            return True, f'BinkP connection to {network.binkp_host}:{network.binkp_port} succeeded.'
        if network.network_type != 'qwk':
            return False, f'Unknown network type {network.network_type!r}.'
        urls = [(network.qwk_download_url or ''), (network.qwk_upload_url or '')]
        is_ftp = any(u.startswith(('ftp://', 'ftps://')) for u in urls)
        if not is_ftp and (network.qwk_host or '').lower() in (
                'dove.synchro.net', 'vert.synchro.net'):
            is_ftp = True   # DOVE-Net is always FTP
        if not is_ftp:
            import urllib.request
            url = f'http://{network.qwk_host}:{network.qwk_port or 80}/'
            # The admin-configured QWK hub host and port, not user input.
            urllib.request.urlopen(url, timeout=10)  # nosec B310
            return True, f'QWK HTTP reachable: {network.qwk_host}:{network.qwk_port}.'
        # FTP is an intentional QWK hub transport.
        import ftplib  # nosec B402
        from urllib.parse import urlparse, unquote
        src = next((u for u in urls if u), '')
        p = urlparse(src) if src else None
        host = (p.hostname if p else '') or network.qwk_host
        port = (p.port if p else None) or network.qwk_port or 21
        user = (unquote(p.username) if p and p.username else network.qwk_username) or 'anonymous'
        pw = (unquote(p.password) if p and p.password else network.qwk_password) or ''
        scheme = (p.scheme if p else 'ftp') or 'ftp'
        ftp_cls = ftplib.FTP_TLS if scheme == 'ftps' else ftplib.FTP
        with ftp_cls() as ftp:
            ftp.connect(host, port, timeout=15)
            ftp.login(user, pw)
            if scheme == 'ftps':
                try:
                    ftp.prot_p()
                except Exception:
                    pass
            listing = []
            try:
                ftp.cwd('/')
                listing.append('/  -> ' + ', '.join(ftp.nlst()[:25]))
            except Exception as exc:
                listing.append(f'/  -> error: {exc}')
            for path in ('qnet', f'qnet/{network.qwk_packet_id or ""}'):
                if not path or path.endswith('/'):
                    continue
                try:
                    listing.append(f'{path}/  -> ' + ', '.join(ftp.nlst(path)[:25]))
                except Exception:
                    pass
        return True, ('FTP login OK as ' + user + ' @ ' + host + ':' + str(port) + '. '
                      + '  ;  '.join(listing))
    except Exception as exc:
        return False, f'Connection test failed: {exc}'


# ---------------------------------------------------------------- areas

BULK_ACTIONS = {
    'set_active': {'is_active': True},
    'set_inactive': {'is_active': False},
    'set_subscribed': {'is_subscribed': True},
    'set_unsubscribed': {'is_subscribed': False},
    'set_active_subscribed': {'is_active': True, 'is_subscribed': True},
    'set_sysop_only': {'is_sysop_only': True},
    'clear_sysop_only': {'is_sysop_only': False},
}


def bulk_update_areas(areas, action, access_level=None):
    """Apply one bulk action to a list of areas (local settings only; no
    AreaFix is sent). Returns how many were changed."""
    if action in BULK_ACTIONS:
        for a in areas:
            for k, v in BULK_ACTIONS[action].items():
                setattr(a, k, v)
    elif action == 'set_access_level' and access_level is not None:
        for a in areas:
            a.min_access_level = int(access_level)
    elif action == 'delete':
        for a in areas:
            db.session.delete(a)
    else:
        raise EchomailOpError('Unknown or incomplete action — nothing changed.')
    db.session.commit()
    return len(areas)


def parse_backbone(text):
    """(tag, name) pairs from an echolist or backbone file: "TAG Name" or
    "TAG - Name"; ; and # lines are comments; tags are upper-cased."""
    out = []
    for line in (text or '').splitlines():
        line = line.strip()
        if not line or line[0] in ';#':
            continue
        parts = line.split(None, 1)
        tag = parts[0].upper()
        if not tag.replace('.', '').replace('_', '').replace('-', '').isalnum():
            continue
        name = parts[1].strip() if len(parts) > 1 else tag
        if name.startswith('- '):
            name = name[2:].strip()
        elif name.startswith('-'):
            name = name[1:].strip()
        out.append((tag, name or tag))
    return out


def decode_backbone(raw):
    """Backbone files are usually ASCII or CP437."""
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('cp437', errors='replace')


def import_echolist(network, text, subscribed=False):
    """Add every area listed that the network doesn't have yet.
    Returns (imported, skipped)."""
    entries = parse_backbone(text)
    if not entries:
        raise EchomailOpError('Paste an echo list or upload a backbone file.')
    imported = skipped = 0
    for tag, name in entries:
        if EchoArea.query.filter_by(network_id=network.id, tag=tag).first():
            skipped += 1
            continue
        db.session.add(EchoArea(network_id=network.id, tag=tag, name=name,
                                is_subscribed=bool(subscribed)))
        imported += 1
    db.session.commit()
    return imported, skipped


def qwk_quick_add(network, text):
    """Create or update QWK areas from "<conference number> <name>" lines
    (tag = the number; an old QWK_<n> tag is renamed). Returns
    (added, updated, skipped)."""
    if network.network_type != 'qwk':
        raise EchomailOpError('Quick-add is for QWK networks only.')
    added = updated = skipped = 0
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.replace(',', ' ').replace('\t', ' ').split(None, 1)
        try:
            conf_num = int(parts[0])
        except (ValueError, IndexError):
            skipped += 1
            continue
        name = parts[1].strip() if len(parts) > 1 else f'Conference {conf_num}'
        tag = str(conf_num)
        existing = EchoArea.query.filter_by(network_id=network.id, tag=tag).first()
        if not existing:
            existing = EchoArea.query.filter_by(network_id=network.id,
                                                tag=f'QWK_{conf_num}').first()
            if existing:
                existing.tag = tag
        if existing:
            existing.name, existing.is_subscribed, existing.is_active = name, True, True
            updated += 1
        else:
            db.session.add(EchoArea(network_id=network.id, tag=tag, name=name,
                                    is_subscribed=True, is_active=True))
            added += 1
    db.session.commit()
    return added, updated, skipped


# ---------------------------------------------------------------- AreaFix

def _binkp_only(network, what):
    if network.network_type != 'binkp':
        raise EchomailOpError(f'{what} only applies to BinkP networks.')


def _send(network, **kw):
    from ..echomail.areafix import send_areafix_request
    return send_areafix_request(network, **kw)


def _tags(raw):
    if isinstance(raw, str):
        raw = raw.replace(',', ' ').split()
    return [t for t in (raw or []) if t]


def areafix_request(network, plus=(), minus=()):
    """Ask the hub to add (+) or drop (-) areas, and mirror that locally
    so the importer accepts the new areas' mail. Returns the netmail id,
    or None when it couldn't be queued (no hub address or password)."""
    plus, minus = _tags(plus), _tags(minus)
    if not plus and not minus:
        raise EchomailOpError('Enter at least one + or - tag.')
    _binkp_only(network, 'AreaFix requests')
    nm_id = _send(network, plus_tags=plus, minus_tags=minus)
    if nm_id:
        for tag in plus:
            up = tag.upper()
            a = EchoArea.query.filter_by(network_id=network.id, tag=up).first()
            if a:
                a.is_subscribed = a.is_active = True
            else:
                db.session.add(EchoArea(network_id=network.id, tag=up, name=up,
                                        is_subscribed=True, is_active=True))
        for tag in minus:
            a = EchoArea.query.filter_by(network_id=network.id, tag=tag.upper()).first()
            if a:
                a.is_subscribed = False
        db.session.commit()
    return nm_id


def subscribe_all(network):
    """Mark every known area subscribed and ask the hub for each by tag
    (many hubs don't honour +ALL). Returns (areas marked, netmail id)."""
    _binkp_only(network, 'Subscribe-all')
    tags = [a.tag for a in EchoArea.query.filter_by(network_id=network.id).all()]
    n = EchoArea.query.filter_by(network_id=network.id).update(
        {EchoArea.is_subscribed: True}, synchronize_session=False)
    db.session.commit()
    if not tags:
        raise EchomailOpError('No local areas configured for this network. Run '
                              '"Bulk Import" first to load a backbone file.')
    return n, _send(network, plus_tags=tags, subject='AreaFix request')


def unsubscribe_all(network):
    _binkp_only(network, 'Unsubscribe-all')
    tags = [a.tag for a in EchoArea.query.filter_by(network_id=network.id).all()]
    n = EchoArea.query.filter_by(network_id=network.id).update(
        {EchoArea.is_subscribed: False}, synchronize_session=False)
    db.session.commit()
    if not tags:
        return 0, None
    return n, _send(network, minus_tags=tags, subject='AreaFix request')


def rescan(network, area=None):
    """Ask the hub to resend an area's backlog (%RESCAN), or every
    subscribed area's. Returns (number of tags, netmail id)."""
    _binkp_only(network, '%RESCAN')
    if area is not None:
        return 1, _send(network, rescan_tags=[area.tag], subject=f'Rescan {area.tag}')
    tags = [a.tag for a in EchoArea.query.filter_by(network_id=network.id,
                                                    is_subscribed=True).all()]
    if not tags:
        raise EchomailOpError('No subscribed areas on this network — nothing to rescan.')
    return len(tags), _send(network, rescan_tags=tags, subject='AreaFix request')


def custom_areafix(network, body, robot='AreaFix'):
    """Queue a netmail to the hub's AreaFix (or FileFix) robot with the
    body as typed. The subject is the AreaFix password (FTS-0024)."""
    from ..models import NetmailMessage
    _binkp_only(network, 'Custom AreaFix')
    body = (body or '').strip()
    if not body:
        raise EchomailOpError('Type one or more AreaFix command lines into the body.')
    if not network.hub_address:
        raise EchomailOpError('Network has no hub_address configured.')
    af_pw = ((getattr(network, 'areafix_password', None) or '').strip()
             or (getattr(network, 'binkp_password', None) or '').strip())
    nm = NetmailMessage(network_id=network.id, from_address=network.our_address,
                        to_address=network.hub_address, from_name='Sysop',
                        to_name=(robot or 'AreaFix').strip() or 'AreaFix',
                        subject=af_pw or 'AreaFix request', body=body,
                        direction='outbound', status='queued', chrs='UTF-8 4',
                        is_local=True, created_at=datetime.datetime.utcnow())
    db.session.add(nm)
    db.session.commit()
    return nm


# ---------------------------------------------------------------- bad areas

def bad_areas(limit=500):
    return BadAreaLog.query.order_by(BadAreaLog.last_seen_at.desc()).limit(limit).all()


def subscribe_bad_area(row):
    """Turn a bad-area entry into a subscribed area, and ask the hub for it
    (BinkP). Returns (tag, netmail id or None)."""
    network = db.session.get(EchomailNetwork, row.network_id)
    tag = row.tag
    a = EchoArea.query.filter_by(network_id=row.network_id, tag=tag).first()
    if a:
        a.is_subscribed = a.is_active = True
    else:
        db.session.add(EchoArea(network_id=row.network_id, tag=tag, name=tag,
                                is_subscribed=True, is_active=True))
    db.session.delete(row)
    db.session.commit()
    nm_id = None
    if network and network.network_type == 'binkp':
        nm_id = _send(network, plus_tags=[tag])
    return tag, nm_id


# ---------------------------------------------------------------- unclaimed netmail

UNCLAIMED_BOT_NAMES = ('areafix', 'area fix', 'areamgr', 'filefix', 'file fix', 'filemgr')


def unclaimed_netmail_query():
    """Inbound netmail that never matched a local user, leaving out
    AreaFix/FileFix robot traffic in either direction. The list and the
    bulk clear share this so they can't drift apart."""
    from ..models import NetmailMessage
    bot = UNCLAIMED_BOT_NAMES
    return NetmailMessage.query.filter(
        NetmailMessage.direction == 'inbound',
        NetmailMessage.to_user_id.is_(None),
        db.func.lower(NetmailMessage.to_name).notin_(bot),
        db.func.lower(NetmailMessage.from_name).notin_(bot))


def unclaimed_netmail(limit=200):
    from ..models import NetmailMessage
    return unclaimed_netmail_query().order_by(NetmailMessage.received_at.desc()).limit(limit).all()


def resolve_reviews(kind, message_id, party, status, by):
    from ..models import PrivateOwnershipReview
    for r in PrivateOwnershipReview.query.filter_by(message_kind=kind, message_id=message_id,
                                                    party=party, status='pending').all():
        r.status = status
        r.resolved_at = datetime.datetime.utcnow()
        r.resolved_by = by


def assign_netmail(nm, user, by):
    """Give an unclaimed netmail to a local user, notifying them as the
    automatic resolver would."""
    nm.to_user_id = user.id
    resolve_reviews('netmail', nm.id, 'to', 'assigned', by)
    db.session.commit()
    try:
        from ..features.notify import notify
        notify(user.id, 'netmail', title=f'Netmail from {nm.from_name}',
               body=nm.subject or '', target_url=f'/netmail/{nm.id}')
    except Exception:
        pass


def clear_unclaimed_netmail():
    n = unclaimed_netmail_query().delete(synchronize_session=False)
    db.session.commit()
    return n


# ---------------------------------------------------------------- private ownership review

OWNERSHIP_REASONS = {
    'inferred_name': 'Matched only by a display or real name',
    'inferred_link': 'Earlier link not confirmed by username or address',
    'ambiguous': 'Name used by more than one account',
    'reserved': 'Addressed to a role name',
    'account_newer': 'Matching account was created after the message',
    'stale_link': 'Linked account no longer exists or is newer',
    'account_deleted': 'Linked account was deleted',
}


def ownership_target(kind, message_id):
    """The private message a review row points at: a NETMAIL-area QWK
    message or an FTN netmail, if it still exists."""
    from ..models import NetmailMessage
    from ..messaging.recipients import is_private_area
    if kind == 'netmail':
        return db.session.get(NetmailMessage, message_id)
    if kind == 'qwk':
        m = db.session.get(EchomailMessage, message_id)
        if m is not None and is_private_area(m.area):
            return m
    return None


def ownership_reviews(limit=300):
    """Pending reviews with what the sysop needs to decide: the message,
    the reason, the earlier owner when it can safely be offered again
    (still exists and predates the message), and a name match to show."""
    from ..models import PrivateOwnershipReview
    from ..messaging.recipients import _stored_at
    rows = []
    for r in (PrivateOwnershipReview.query.filter_by(status='pending')
              .order_by(PrivateOwnershipReview.id).limit(limit).all()):
        m = ownership_target(r.message_kind, r.message_id)
        prefill = None
        if r.reason in ('inferred_link', 'account_deleted') and r.previous_user_id \
                and m is not None:
            prev = db.session.get(User, r.previous_user_id)
            stored = _stored_at(m)
            if prev is not None and prev.created_at and stored and prev.created_at <= stored:
                prefill = prev
        holder = None
        if r.reason in ('inferred_name', 'account_newer', 'reserved') and r.suggested_user_id:
            holder = db.session.get(User, r.suggested_user_id)
        rows.append({'review': r, 'msg': m, 'reason': OWNERSHIP_REASONS.get(r.reason, r.reason),
                     'prefill': prefill, 'holder': holder})
    return rows


def set_message_owner(kind, message_id, party, action, by, username=None):
    """Assign (exact username), clear (admin-only) or dismiss the owner
    question for one private message. Returns the assigned user or None."""
    if kind not in ('qwk', 'netmail') or party not in ('to', 'from'):
        raise EchomailOpError('Unknown message kind or party.')
    m = ownership_target(kind, message_id)
    if m is None:
        raise EchomailOpError('No such private message.')
    if action == 'dismiss':
        resolve_reviews(kind, message_id, party, 'dismissed', by)
        db.session.commit()
        return None
    if action == 'clear':
        setattr(m, f'{party}_user_id', None)
        resolve_reviews(kind, message_id, party, 'cleared', by)
        db.session.commit()
        return None
    if action != 'assign':
        raise EchomailOpError('Unknown action.')
    username = (username or '').strip()
    user = (User.query.filter(db.func.lower(User.username) == username.lower()).first()
            if username else None)
    if user is None:
        raise EchomailOpError('No account with that exact username.')
    setattr(m, f'{party}_user_id', user.id)
    m.owner_resolved = True
    resolve_reviews(kind, message_id, party, 'assigned', by)
    db.session.commit()
    return user


# ---------------------------------------------------------------- AKAs and FREQ

AKA_RE = re.compile(r'^\d+:\d+/\d+(\.\d+)?$')


def list_akas(user):
    return (UserAka.query.filter_by(user_id=user.id)
            .order_by(UserAka.is_primary.desc(), UserAka.address).all())


def add_aka(user, address, domain='fidonet'):
    address = (address or '').strip()
    domain = (domain or 'fidonet').strip().lower() or 'fidonet'
    if not AKA_RE.match(address):
        raise EchomailOpError(f'Bad FTN address: {address!r} (use zone:net/node[.point])')
    if UserAka.query.filter_by(user_id=user.id, address=address).first():
        raise EchomailOpError('That AKA already exists.')
    aka = UserAka(user_id=user.id, address=address, domain=domain,
                  is_primary=not UserAka.query.filter_by(user_id=user.id).first())
    db.session.add(aka)
    db.session.commit()
    return aka


def set_primary_aka(aka):
    UserAka.query.filter_by(user_id=aka.user_id).update({UserAka.is_primary: False})
    aka.is_primary = True
    db.session.commit()


def add_freq(target_address, filename_pattern, password=None, requested_by=None):
    target = (target_address or '').strip()
    pattern = (filename_pattern or '').strip()
    if not target or len(target) > 60:
        raise EchomailOpError('Enter the peer FTN address (e.g. 1:234/567).')
    if not pattern or len(pattern) > 120:
        raise EchomailOpError('Enter a filename or wildcard (no path).')
    password = (password or '').strip()
    if len(password) > 80:
        raise EchomailOpError('The password is at most 80 characters.')
    req = FreqRequest(target_address=target, filename_pattern=pattern,
                      password=password or None,
                      requested_by_id=requested_by.id if requested_by else None)
    db.session.add(req)
    db.session.commit()
    return req


def list_freqs(limit=200):
    return FreqRequest.query.order_by(FreqRequest.created_at.desc()).limit(limit).all()
