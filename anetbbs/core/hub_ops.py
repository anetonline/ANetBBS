"""Echomail hub administration shared by the web admin
(anetbbs/web/hub_admin.py) and the command-line tools (anetbbs-cfg's
Echomail Hub section, anetbbs-admin): hub identities, downstream BinkP
and QWK nodes and their subscriptions, the hold queue, network join
requests and nodelist generation.

Every function here needs a Flask app context. Refused requests raise
HubOpError with a message for the sysop. The mailer is imported inside
each function so tests that patch anetbbs.mailer keep working.
"""
import datetime
import os
import re
import secrets
import string

from ..models import (db, BinkPNode, EchoAreaNode, BinkPHoldQueue, QWKNode, QWKNodeLastSent,
                      EchoArea, EchomailNetwork, NetworkJoinConfig, NetworkJoinRequest,
                      HubIdentity, _default_hub_identity_id, FileEchoSubscription, FileArea)
from ..echomail.routing import parse_address, format_address


class HubOpError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


def _text(v, limit=None):
    v = (v or '').strip() if isinstance(v, str) or v is None else str(v).strip()
    return v[:limit] if limit else v


def _int_in(v, lo, hi, label, default=None):
    if v in (None, ''):
        return default
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise HubOpError(f'{label} must be a whole number.')
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        rng = f'{lo} to {hi}' if hi is not None else f'at least {lo}'
        raise HubOpError(f'{label} must be {rng}.')
    return n


# ---------------------------------------------------------------- hub identities

SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]*$')


def resolve_identity(identity_id=None):
    """A HubIdentity by id, or the install's default identity."""
    if identity_id:
        try:
            identity = db.session.get(HubIdentity, int(identity_id))
        except (TypeError, ValueError):
            identity = None
        if identity:
            return identity
    return HubIdentity.query.filter_by(is_default=True).first()


def set_default_identity(identity):
    """Exactly one HubIdentity is the default (enforced here, not by the
    database)."""
    HubIdentity.query.filter(HubIdentity.id != identity.id).update({'is_default': False})
    identity.is_default = True
    db.session.commit()


def save_identity(data, identity=None):
    name = _text(data.get('name'))
    if not name or len(name) > 100:
        raise HubOpError('A name is 1 to 100 characters.')
    slug = _text(data.get('slug')).lower()
    if not slug or len(slug) > 50 or not SLUG_RE.match(slug):
        raise HubOpError('The slug is lowercase letters, digits and hyphens only.')
    clash = HubIdentity.query.filter(HubIdentity.slug == slug)
    if identity is not None:
        clash = clash.filter(HubIdentity.id != identity.id)
    if clash.first():
        raise HubOpError('That URL slug is already in use by another hub identity.')
    qwk = _text(data.get('qwk_hub_id')).upper()
    domain = _text(data.get('binkp_domain')).lower()
    if len(qwk) > 16 or len(domain) > 8:
        raise HubOpError('The QWK hub ID is at most 16 characters and the FTN domain at most 8.')
    vals = dict(
        name=name, slug=slug, qwk_hub_id=qwk or None,
        binkp_zone=_int_in(data.get('binkp_zone'), 1, None, 'BinkP zone'),
        binkp_net=_int_in(data.get('binkp_net'), 1, None, 'BinkP net'),
        binkp_hub_node=_int_in(data.get('binkp_hub_node'), 1, None, 'Hub node', 1) or 1,
        binkp_domain=domain or None,
        nodelist_sysop=_text(data.get('nodelist_sysop'), 100) or None,
        nodelist_location=_text(data.get('nodelist_location'), 100) or None,
        nodelist_phone=_text(data.get('nodelist_phone'), 50) or None,
        nodelist_speed=_int_in(data.get('nodelist_speed'), 300, None, 'Nodelist speed', 115200) or 115200,
        is_active=bool(data.get('is_active')),
    )
    if identity is None:
        identity = HubIdentity(is_default=False, **vals)
        db.session.add(identity)
    else:
        for k, v in vals.items():
            setattr(identity, k, v)
    db.session.commit()
    if data.get('is_default') and not identity.is_default:
        set_default_identity(identity)
    return identity


def delete_identity(identity):
    if HubIdentity.query.count() <= 1:
        raise HubOpError('Cannot delete the only hub identity.')
    if identity.is_default:
        raise HubOpError('Cannot delete the default hub identity — set another one as '
                         'default first.')
    if (EchomailNetwork.query.filter_by(hub_identity_id=identity.id).count()
            or BinkPNode.query.filter_by(hub_identity_id=identity.id).count()
            or QWKNode.query.filter_by(hub_identity_id=identity.id).count()):
        raise HubOpError('Cannot delete a hub identity that still has networks or '
                         'downstream nodes assigned to it — reassign or remove those '
                         'first.')
    db.session.delete(identity)
    db.session.commit()


# ---------------------------------------------------------------- BinkP nodes

def find_binkp_node(address, exclude=None):
    """The node with this FTN address, comparing point notation the way
    connection-time matching does ("21:3/100" == "21:3/100.0")."""
    address = _text(address)
    parsed = parse_address(address)
    if parsed:
        canonical = format_address(*parsed)
        for node in BinkPNode.query.all():
            p = parse_address(node.ftn_address)
            if p and format_address(*p) == canonical and node is not exclude:
                return node
        return None
    node = BinkPNode.query.filter_by(ftn_address=address).first()
    return None if node is exclude else node


def save_binkp_node(data, node=None):
    """Create (node=None) or update a downstream BinkP node. A blank
    password on update keeps the current one."""
    name = _text(data.get('name'))
    address = _text(data.get('ftn_address'))
    if not name or len(name) > 100:
        raise HubOpError('A friendly name is 1 to 100 characters.')
    if not address or len(address) > 60:
        raise HubOpError('An FTN address is required (e.g. 1:337/100).')
    password = data.get('password') or ''
    if node is None and not password:
        raise HubOpError('Session password is required when creating a new node.')
    if find_binkp_node(address, exclude=node):
        raise HubOpError('A node with that FTN address already exists.')
    vals = dict(
        name=name, ftn_address=address,
        sysop=_text(data.get('sysop'), 100) or None,
        system_name=_text(data.get('system_name'), 100) or None,
        location=_text(data.get('location'), 100) or None,
        email=_text(data.get('email'), 200) or None,
        phone=_text(data.get('phone'), 50) or None,
        baud=_int_in(data.get('baud'), 300, None, 'Baud', 115200) or 115200,
        is_active=bool(data.get('is_active', True)),
        hub_identity_id=data.get('hub_identity_id') or None,
        network_id=data.get('network_id') or None,
        binkp_host=_text(data.get('binkp_host'), 255) or None,
        binkp_port=_int_in(data.get('binkp_port'), 1, 65535, 'BinkP port', 24554) or 24554,
        binkp_tls=bool(data.get('binkp_tls')),
        compress_outbound=bool(data.get('compress_outbound')),
        poll_interval_minutes=_int_in(data.get('poll_interval_minutes') or None, 5, 10080,
                                      'Auto-poll interval') or None,
        notes=_text(data.get('notes')) or None,
    )
    if node is None:
        node = BinkPNode(password=password, **vals)
        db.session.add(node)
    else:
        for k, v in vals.items():
            setattr(node, k, v)
        if password:
            node.password = password
    db.session.commit()
    return node


def poll_binkp_node(app, node):
    """Dial out to a downstream node now and push its hold queue
    (synchronous)."""
    if not (node.binkp_host or '').strip():
        raise HubOpError(f'{node.name} has no BinkP host configured -- it can only poll in, '
                         'not be dialed out to. Set a host first.')
    from ..echomail.poller import poll_node_now
    return poll_node_now(app, node.id)


def _cross_identity(node, area):
    return (node.hub_identity_id is not None and area.network.hub_identity_id is not None
            and area.network.hub_identity_id != node.hub_identity_id)


def subscribe_echo(node, area):
    """Subscribe a BinkP node to an echo area. A node can't take areas of
    another hub identity's network (the tosser would deliver them)."""
    if _cross_identity(node, area):
        raise HubOpError(f'{area.tag} belongs to a different hub identity than '
                         f'{node.ftn_address} -- refusing to cross-subscribe.')
    if EchoAreaNode.query.filter_by(node_id=node.id, echo_area_id=area.id).first():
        return False
    db.session.add(EchoAreaNode(node_id=node.id, echo_area_id=area.id))
    db.session.commit()
    return True


def unsubscribe_echo(node, area):
    row = EchoAreaNode.query.filter_by(node_id=node.id, echo_area_id=area.id).first()
    if row:
        db.session.delete(row)
        db.session.commit()
    return row is not None


def _areas_for(node, network_ids, network_type):
    q = (EchoArea.query.join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
         .filter(EchoArea.is_active == True,  # noqa: E712
                 EchomailNetwork.network_type == network_type,
                 EchomailNetwork.id.in_(network_ids)))
    if node.hub_identity_id is not None:
        q = q.filter(db.or_(EchomailNetwork.hub_identity_id == node.hub_identity_id,
                            EchomailNetwork.hub_identity_id.is_(None)))
    return q.order_by(EchoArea.tag).all()


def subscribe_all_echo(node, network_ids):
    """Subscribe a BinkP node to every active area of the given binkp
    networks (same hub identity only). Returns how many were added."""
    if not network_ids:
        raise HubOpError('Pick at least one network before subscribing to all its areas.')
    already = {s.echo_area_id for s in node.subscriptions.all()}
    added = 0
    for area in _areas_for(node, network_ids, 'binkp'):
        if area.id not in already:
            db.session.add(EchoAreaNode(node_id=node.id, echo_area_id=area.id))
            added += 1
    if added:
        db.session.commit()
    return added


def node_echo_areas(node):
    ids = {s.echo_area_id for s in node.subscriptions.all()}
    return (EchoArea.query.filter(EchoArea.id.in_(ids)).order_by(EchoArea.tag).all()
            if ids else [])


def subscribe_file(node, area):
    if FileEchoSubscription.query.filter_by(file_area_id=area.id,
                                            peer_address=node.ftn_address).first():
        return False
    db.session.add(FileEchoSubscription(file_area_id=area.id, peer_address=node.ftn_address))
    db.session.commit()
    return True


def unsubscribe_file(node, area):
    row = FileEchoSubscription.query.filter_by(file_area_id=area.id,
                                               peer_address=node.ftn_address).first()
    if row:
        db.session.delete(row)
        db.session.commit()
    return row is not None


def subscribe_all_files(node):
    already = {s.file_area_id for s in
               FileEchoSubscription.query.filter_by(peer_address=node.ftn_address).all()}
    added = 0
    for area in FileArea.query.filter_by(is_active=True).all():
        if area.id not in already:
            db.session.add(FileEchoSubscription(file_area_id=area.id,
                                                peer_address=node.ftn_address))
            added += 1
    if added:
        db.session.commit()
    return added


def catch_up(node, area):
    """Queue every existing message in a subscribed area for this node."""
    from ..echomail.tosser import toss_area_messages
    return toss_area_messages(area.id, node_id=node.id)


def flush_hold_queue(node):
    n = BinkPHoldQueue.query.filter_by(node_id=node.id, status='pending').delete()
    db.session.commit()
    return n


def hold_queue(status='pending', node=None, limit=200):
    q = BinkPHoldQueue.query
    if status in ('pending', 'sent', 'failed'):
        q = q.filter_by(status=status)
    if node is not None:
        q = q.filter_by(node_id=node.id)
    return q.order_by(BinkPHoldQueue.queued_at.desc()).limit(limit).all()


# ---------------------------------------------------------------- QWK nodes

PACKET_ID_RE = re.compile(r'^[A-Z0-9]{2,8}$')


def save_qwk_node(data, node=None):
    """Create or update a downstream QWK node. The packet ID becomes a
    directory name, so only 2-8 letters and digits are accepted."""
    pid = _text(data.get('packet_id')).upper()
    if not PACKET_ID_RE.match(pid):
        raise HubOpError('Packet ID must be 2-8 letters and digits.')
    name = _text(data.get('name'))
    if not name or len(name) > 100:
        raise HubOpError('A BBS name is 1 to 100 characters.')
    password = data.get('password') or ''
    if node is None and not password:
        raise HubOpError('Download password is required when creating a new node.')
    clash = QWKNode.query.filter(QWKNode.packet_id == pid)
    if node is not None:
        clash = clash.filter(QWKNode.id != node.id)
    if clash.first():
        raise HubOpError('A node with that Packet ID already exists.')
    vals = dict(packet_id=pid, name=name,
                sysop=_text(data.get('sysop'), 100) or None,
                email=_text(data.get('email'), 200) or None,
                is_active=bool(data.get('is_active', True)),
                hub_identity_id=data.get('hub_identity_id') or None,
                notes=_text(data.get('notes')) or None)
    if node is None:
        node = QWKNode(password=password, **vals)
        db.session.add(node)
    else:
        for k, v in vals.items():
            setattr(node, k, v)
        if password:
            node.password = password
    db.session.commit()
    return node


def qwk_conf_number_for(node_id, area, log=None):
    """The conference number for a QWK subscription to *area*: fixed and
    shared by every node, because QWK carries only the number and a QWK
    area's tag IS its conference number. A non-numeric tag (legacy data)
    falls back to the next free per-node number, with a warning."""
    tag = (area.tag or '').strip()
    if tag.isdigit():
        return int(tag)
    if log is not None:
        log.warning('QWK subscribe: area %r (id=%s) has a non-numeric tag %r -- '
                    'falling back to per-node auto-increment. This area needs its '
                    'tag fixed to a real conference number; posts into it will be '
                    'silently dropped as conference 0 otherwise.',
                    area.name, area.id, area.tag)
    max_conf = (db.session.query(db.func.max(QWKNodeLastSent.conf_number))
                .filter_by(node_id=node_id).scalar() or 0)
    return max_conf + 1


def qwk_subscribe(node, area, log=None):
    """Returns the conference number, or None if already subscribed."""
    if _cross_identity(node, area):
        raise HubOpError(f'{area.tag} belongs to a different hub identity than '
                         f'{node.packet_id} -- refusing to cross-subscribe.')
    if QWKNodeLastSent.query.filter_by(node_id=node.id, echo_area_id=area.id).first():
        return None
    conf = qwk_conf_number_for(node.id, area, log)
    db.session.add(QWKNodeLastSent(node_id=node.id, echo_area_id=area.id, conf_number=conf))
    db.session.commit()
    return conf


def qwk_unsubscribe(node, area):
    row = QWKNodeLastSent.query.filter_by(node_id=node.id, echo_area_id=area.id).first()
    if row:
        db.session.delete(row)
        db.session.commit()
    return row is not None


def qwk_subscribe_all(node, network_ids, log=None):
    if not network_ids:
        raise HubOpError('Pick at least one network before subscribing to all its areas.')
    already = {s.echo_area_id for s in QWKNodeLastSent.query.filter_by(node_id=node.id).all()}
    added = 0
    for area in _areas_for(node, network_ids, 'qwk'):
        if area.id not in already:
            db.session.add(QWKNodeLastSent(node_id=node.id, echo_area_id=area.id,
                                           conf_number=qwk_conf_number_for(node.id, area, log)))
            added += 1
    if added:
        db.session.commit()
    return added


def qwk_subscriptions(node):
    return (QWKNodeLastSent.query.filter_by(node_id=node.id)
            .join(EchoArea, QWKNodeLastSent.echo_area_id == EchoArea.id)
            .order_by(EchoArea.tag).all())


def qwk_reset_high_water(node, area):
    """The node re-receives every message in the area on its next poll."""
    row = QWKNodeLastSent.query.filter_by(node_id=node.id, echo_area_id=area.id).first()
    if row:
        row.last_message_id = None
        db.session.commit()
    return row is not None


# ---------------------------------------------------------------- network join requests

def join_archive_dir(app):
    return app.config.get('NETWORK_JOIN_ARCHIVE_DIR',
                          os.path.join(app.config['DATA_DIR'], 'network_join_archive'))


def next_binkp_node_address(zone, net, hub_identity_id=None):
    """1200:1/2, then /3, ... Node 1 is the hub itself, so numbering starts
    at 2. Scoped to hub_identity_id when given, so two identities reusing
    a zone:net don't collide."""
    q = db.session.query(BinkPNode.ftn_address)
    if hub_identity_id is not None:
        q = q.filter(BinkPNode.hub_identity_id == hub_identity_id)
    highest = 1
    for (addr,) in q.all():
        parsed = parse_address(addr)
        if parsed and parsed[0] == zone and parsed[1] == net:
            highest = max(highest, parsed[2])
    return format_address(zone, net, highest + 1)


def save_join_config(identity, enabled, network_name, intro_text, zone=None, net=None):
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    cfg.enabled = bool(enabled)
    cfg.network_name = _text(network_name, 100)
    cfg.intro_text = _text(intro_text)
    cfg.binkp_zone = int(zone) if str(zone or '').strip().isdigit() else None
    cfg.binkp_net = int(net) if str(net or '').strip().isdigit() else None
    db.session.commit()
    return cfg


def install_infopack(app, identity, path, original_name=None):
    """Copy an infopack .zip into the identity's join directory and pick
    its rules text, as the web upload does. Returns the member picked as
    rules (or None when the zip has no .txt files)."""
    import shutil
    from werkzeug.utils import secure_filename
    from ..echomail.network_join import (auto_pick_rules_member, extract_member_text,
                                         join_dir_for_identity)
    original_name = original_name or os.path.basename(path)
    if not original_name.lower().endswith('.zip'):
        raise HubOpError('Infopack must be a .zip file.')
    if not os.path.isfile(path):
        raise HubOpError(f'No such file: {path}')
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    stored = secure_filename(original_name) or 'infopack.zip'
    join_dir = join_dir_for_identity(app.config, identity)
    os.makedirs(join_dir, exist_ok=True)
    dest = os.path.join(join_dir, stored)
    shutil.copyfile(path, dest)
    now = datetime.datetime.utcnow()
    cfg.infopack_filename, cfg.infopack_original_filename = stored, original_name
    cfg.infopack_uploaded_at, cfg.infopack_size = now, os.path.getsize(dest)
    picked = auto_pick_rules_member(dest)
    cfg.rules_member_name = picked or None
    cfg.rules_text = extract_member_text(dest, picked) if picked else None
    if picked:
        cfg.rules_text_extracted_at = now
    db.session.commit()
    return picked


def pick_rules_member(app, identity, member):
    from ..echomail.network_join import extract_member_text, join_dir_for_identity
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    member = _text(member)
    if not cfg.infopack_filename or not member:
        raise HubOpError('No infopack uploaded yet.')
    text = extract_member_text(os.path.join(join_dir_for_identity(app.config, identity),
                                            cfg.infopack_filename), member)
    if text is None:
        raise HubOpError(f'Could not extract "{member}" from the infopack.')
    cfg.rules_member_name, cfg.rules_text = member, text
    cfg.rules_text_extracted_at = datetime.datetime.utcnow()
    db.session.commit()


def join_requests(status='pending', identity_id=None, limit=500):
    q = NetworkJoinRequest.query
    q = q.filter_by(status='pending') if status == 'pending' else \
        q.filter(NetworkJoinRequest.status != 'pending')
    if identity_id:
        q = q.filter_by(hub_identity_id=identity_id)
    order = (NetworkJoinRequest.created_at.asc() if status == 'pending'
             else NetworkJoinRequest.reviewed_at.desc())
    return q.order_by(order).limit(limit).all()


def archive_join_request(app, req, archived_by):
    """Snapshot an application to DATA_DIR/network_join_archive/ (not
    served by any web route). Returns the file name."""
    import json
    from werkzeug.utils import secure_filename

    def _iso(dt):
        return dt.isoformat() if dt else None
    payload = {
        'id': req.id, 'status': req.status,
        'applicant': {'name': req.name, 'location': req.location, 'email': req.email,
                      'bbs_name': req.bbs_name, 'bbs_software': req.bbs_software,
                      'bbs_os': req.bbs_os, 'telnet_address': req.telnet_address,
                      'website_url': req.website_url},
        'binkp': {'ftn_address_requested': req.binkp_ftn_address,
                  'crash_or_hold': req.binkp_crash_or_hold,
                  'assigned_node_id': req.binkp_node_id,
                  'generated_password': req.generated_binkp_password},
        'qwk': {'packet_id': req.qwk_packet_id, 'assigned_node_id': req.qwk_node_id,
                'generated_password': req.generated_qwk_password},
        'notes': req.notes, 'rules_ack': req.rules_ack,
        'submission_meta': {'ip_address': req.ip_address, 'user_agent': req.user_agent,
                            'created_at': _iso(req.created_at)},
        'review': {'reviewed_at': _iso(req.reviewed_at), 'reviewed_by': req.reviewed_by,
                   'deny_reason': req.deny_reason},
        'archived_at': _iso(datetime.datetime.utcnow()),
        'archived_by': archived_by,
    }
    archive_dir = join_archive_dir(app)
    os.makedirs(archive_dir, exist_ok=True)
    stamp = datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S')
    filename = f'{req.id:05d}_{secure_filename(req.bbs_name) or "application"}_{stamp}.json'
    with open(os.path.join(archive_dir, filename), 'w', encoding='utf-8') as f:
        json.dump(payload, f, indent=2)
    return filename


def send_join_approval_email(req):
    """Email the credentials of an ALREADY-approved request, reading the
    persisted node links and generated passwords -- so a resend works any
    time later and always matches the first send. Never regenerates a
    password (an applicant may already have the first one). Records the
    outcome on req and commits. Returns (ok, message)."""
    from ..mailer import smtp_enabled, send_email

    if not smtp_enabled():
        return False, ('SMTP relay is not configured, so you\'ll need to '
                       'relay the generated credentials to the applicant '
                       'yourself.')
    binkp_node = db.session.get(BinkPNode, req.binkp_node_id) if req.binkp_node_id else None
    qwk_node = db.session.get(QWKNode, req.qwk_node_id) if req.qwk_node_id else None
    binkp_password = req.generated_binkp_password
    qwk_password = req.generated_qwk_password
    binkp_network = binkp_node.network if binkp_node else None

    lines = [f'Hi {req.name},', '',
             f'Your application to join as {req.bbs_name} has been approved!', '']
    if binkp_node and binkp_password:
        _parsed = parse_address(binkp_node.ftn_address)
        node_number = _parsed[2] if _parsed else None
        port = binkp_network.binkp_port if binkp_network else 24554
        lines += [f'BinkP address: {binkp_node.ftn_address}']
        if node_number is not None:
            lines.append(f'Assigned node number: {node_number}')
        lines += [f'BinkP port: {port}',
                  f'BinkP session password: {binkp_password}', '']
        hub_addr = binkp_network.our_address if binkp_network else None
        if hub_addr:
            areafix_pw = ((binkp_network.areafix_password or binkp_password)
                          if binkp_network else binkp_password)
            lines += [
                'You start with NO echo/file area subscriptions -- send '
                'these to get areas flowing:',
                '',
                f'To subscribe to echomail areas, send a netmail to '
                f'"AreaFix" at {hub_addr}',
                f'with your AreaFix password ({areafix_pw}) in the '
                f'Subject line, and one command',
                'per line in the body, e.g.:',
                '',
                '  +ALL            subscribe to every available echo area',
                '  +FIDO.GENERAL   subscribe to one area by tag',
                '  %LIST           list your current subscriptions',
                '  %HELP           full command list',
                '',
                f'For file echoes, send the same kind of netmail to '
                f'"FileFix" at {hub_addr}',
                'instead -- same password, same command syntax.', '',
            ]
    if qwk_node and qwk_password:
        lines += [f'QWK packet ID: {qwk_node.packet_id}',
                  f'QWK password: {qwk_password}', '']

    ok, err = send_email(req.email, 'Your network join application was approved',
                         '\n'.join(lines))
    now = datetime.datetime.utcnow()
    req.email_last_attempt_at = now
    if ok:
        req.email_sent_at = now
        req.email_error = None
    else:
        req.email_error = err or 'unknown error'
    db.session.commit()
    if ok:
        return True, f'Credentials emailed to {req.email}.'
    return False, (f'Credentials email failed to send ({err}) -- relay '
                   f'them to {req.email} manually.')


def approve_join_request(req, reviewed_by):
    """Approve a pending request: create a BinkP node and/or a QWK node
    from what the applicant filled in, with hub-generated passwords, then
    email the credentials (best effort). Returns (email_ok, email_message)."""
    from ..echomail.routing import self_hub_binkp_network

    if req.status != 'pending':
        raise HubOpError('Request is no longer pending.')
    if not req.binkp_ftn_address and not req.qwk_packet_id:
        raise HubOpError('Request has neither a BinkP address nor a QWK packet ID '
                         '-- nothing to approve.')
    alphabet = string.ascii_letters + string.digits
    identity_id = req.hub_identity_id or _default_hub_identity_id()
    cfg = NetworkJoinConfig.get(hub_identity_id=identity_id)
    identity = db.session.get(HubIdentity, identity_id)
    # The join form's own zone:net wins when set; otherwise the identity's,
    # so auto-numbering works without configuring zone:net twice.
    zone = cfg.binkp_zone or (identity.binkp_zone if identity else None)
    net = cfg.binkp_net or (identity.binkp_net if identity else None)
    binkp_address = None
    if req.binkp_ftn_address:
        binkp_address = (next_binkp_node_address(zone, net, hub_identity_id=identity_id)
                         if zone and net else req.binkp_ftn_address.strip())
        if BinkPNode.query.filter_by(ftn_address=binkp_address).first():
            raise HubOpError(f'BinkP address {binkp_address} is already taken '
                             f'-- deny this request or edit first.')
    qwk_pid = None
    if req.qwk_packet_id:
        qwk_pid = req.qwk_packet_id.strip().upper()
        # From the public form; it becomes the node's FTP home directory.
        if not PACKET_ID_RE.match(qwk_pid):
            raise HubOpError(f'QWK packet ID {qwk_pid!r} is not valid (2-8 letters/'
                             f'digits only) -- deny this request or edit it first.')
        if QWKNode.query.filter_by(packet_id=qwk_pid).first():
            raise HubOpError(f'QWK packet ID {qwk_pid} is already taken '
                             f'-- deny this request or edit first.')

    if req.binkp_ftn_address:
        password = ''.join(secrets.choice(alphabet) for _ in range(16))
        network = self_hub_binkp_network(identity_id)
        node = BinkPNode(name=req.bbs_name, ftn_address=binkp_address, password=password,
                         sysop=req.name, system_name=req.bbs_name, location=req.location,
                         email=req.email, is_active=True, hub_identity_id=identity_id,
                         network_id=network.id if network else None,
                         notes=f'Auto-created from network join request #{req.id}.')
        db.session.add(node)
        db.session.flush()
        req.binkp_node_id, req.generated_binkp_password = node.id, password
    if qwk_pid:
        password = ''.join(secrets.choice(alphabet) for _ in range(16))
        node = QWKNode(packet_id=qwk_pid, name=req.bbs_name, sysop=req.name, email=req.email,
                       password=password, is_active=True, hub_identity_id=identity_id,
                       notes=f'Auto-created from network join request #{req.id}.')
        db.session.add(node)
        db.session.flush()
        req.qwk_node_id, req.generated_qwk_password = node.id, password
    req.status = 'approved'
    req.reviewed_at = datetime.datetime.utcnow()
    req.reviewed_by = reviewed_by
    db.session.commit()
    return send_join_approval_email(req)


def deny_join_request(req, reason, reviewed_by):
    from ..mailer import smtp_enabled, send_email
    if req.status != 'pending':
        raise HubOpError('Request is no longer pending.')
    reason = _text(reason)
    req.status = 'denied'
    req.reviewed_at = datetime.datetime.utcnow()
    req.reviewed_by = reviewed_by
    req.deny_reason = reason or None
    db.session.commit()
    if smtp_enabled():
        body = (f'Hi {req.name},\n\nYour application to join as '
                f'{req.bbs_name} was not approved.'
                + (f'\n\nReason: {reason}' if reason else ''))
        send_email(req.email, 'Your network join application', body)


# ---------------------------------------------------------------- nodelist

def generate_nodelist_now(app):
    """Run the nodelist-generation event now. Returns (ok, output)."""
    from ..events.runner import fire
    from ..models import ScheduledEvent
    event = ScheduledEvent.query.filter_by(handler_key='hub_generate_nodelist').first()
    if event is None:
        raise HubOpError('No nodelist-generation event is configured.')
    return fire(app, event.id)
