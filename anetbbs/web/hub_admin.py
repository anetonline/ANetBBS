# anetbbs/web/hub_admin.py
"""
Hub administration — manage downstream BinkP nodes and QWK nodes.

Sits under /admin/echomail/hub/ alongside the existing echomail_admin blueprint.
All routes require admin login.

This entire blueprint only makes sense on the ONE install designated as
the network hub (REGISTRY_MODE_ENABLED=true) -- a peer install has no
downstream BinkP/QWK nodes of its own to manage. Previously every
install exposed this same admin UI (including the QWK "Node Requests"
review queue), so a sysop applying for a node via the terminal wizard
on ANY install would have their request land in THAT install's own
local queue instead of the real hub's -- "all the sysops try to put in
for a node and it goes to their system." Gated with a blueprint-wide
before_request check below.
"""
import os
import threading

from flask import (Blueprint, render_template, redirect, url_for,
                   flash, request, abort, current_app)
from flask_login import login_required, current_user
from wtforms import (StringField, TextAreaField, SubmitField, IntegerField,
                     BooleanField, PasswordField, SelectField)
from wtforms.validators import DataRequired, Length, Optional, NumberRange, Regexp
from flask_wtf import FlaskForm

from ..models import (db, BinkPNode, EchoAreaNode, BinkPHoldQueue,
                       QWKNode, QWKNodeLastSent, EchoArea, EchomailNetwork,
                       QWKNodeRequest, NetworkJoinConfig, NetworkJoinRequest,
                       HubIdentity, _default_hub_identity_id,
                       FileEchoSubscription, FileArea)
from ..core.activity_log import web_log_activity

hub_admin_bp = Blueprint('hub_admin', __name__, url_prefix='/admin/echomail/hub')


@hub_admin_bp.before_request
def _require_hub_mode():
    """404 the entire blueprint on any install that isn't the designated
    hub -- see the module docstring for why this matters."""
    if not current_app.config.get('REGISTRY_MODE_ENABLED'):
        abort(404)


from .access_control import require_admin as _admin_required


from ..core import hub_ops  # noqa: E402  (rules shared with anetbbs-cfg)

_resolve_admin_identity = hub_ops.resolve_identity


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------

class BinkPNodeForm(FlaskForm):
    name = StringField('Friendly Name', validators=[DataRequired(), Length(max=100)])
    ftn_address = StringField('FTN Address (e.g. 1:337/100)',
                              validators=[DataRequired(), Length(max=60)])
    # Optional, not DataRequired: on the edit route (see edit_binkp_node)
    # leaving this blank means "keep the current password" -- a
    # DataRequired() here silently blocked EVERY edit (including fixing a
    # typo'd name/address) unless the admin retyped a new password,
    # forcibly rotating credentials the node's own sysop might not have
    # been told about. Node creation (new_binkp_node) enforces its own
    # "password required" check explicitly since this validator no longer
    # does that for it.
    password = PasswordField('Session Password', validators=[Optional(), Length(max=255)])
    sysop = StringField('Sysop Name', validators=[Optional(), Length(max=100)])
    system_name = StringField('System Name', validators=[Optional(), Length(max=100)])
    location = StringField('Location', validators=[Optional(), Length(max=100)])
    email = StringField('Sysop Email', validators=[Optional(), Length(max=200)])
    phone = StringField('Phone (for nodelist)', validators=[Optional(), Length(max=50)])
    baud = IntegerField('Baud Rate (for nodelist)', default=115200,
                        validators=[Optional(), NumberRange(min=300)])
    is_active = BooleanField('Active', default=True)
    # Optional dial-out address for hub-initiated polling (Poll Now) --
    # see BinkPNode.binkp_host. Blank means poll-in only.
    binkp_host = StringField('BinkP Host (for Poll Now -- leave blank if poll-in only)',
                             validators=[Optional(), Length(max=255)])
    binkp_port = IntegerField('BinkP Port', default=24554,
                              validators=[Optional(), NumberRange(1, 65535)])
    binkp_tls = BooleanField('Use TLS when polling this node', default=False)
    compress_outbound = BooleanField(
        'Compress outbound bundles sent to this node (ArcMail/FTS-0006 ZIP) '
        '-- the node\'s own sysop can also turn this on/off remotely via '
        'AreaFix "%COMPRESS GZIP" / "%COMPRESS OFF"', default=False)
    # Blank/0 = manual "Poll Now" only, matching BinkPNode.poll_interval_minutes'
    # own NULL-means-opt-out semantics -- see that column's comment.
    # Only meaningful once binkp_host is also set.
    poll_interval_minutes = IntegerField(
        'Auto-Poll Interval (minutes, blank = manual Poll Now only)',
        validators=[Optional(), NumberRange(5, 10080)])
    # Populated dynamically in the route (SelectField needs live choices,
    # not a class-body constant) -- see _populate_identity_choices().
    # Only rendered/shown when more than one HubIdentity exists; a
    # single-hub install's one-and-only default identity is always
    # used with no picker in the way.
    hub_identity_id = SelectField('Hub Identity', coerce=int, validators=[Optional()])
    # Populated dynamically in the route -- see _populate_network_choices().
    # Which binkp EchomailNetwork this node's mail belongs to. Only
    # ambiguous (and only then worth showing) when the selected hub
    # identity owns more than one binkp network; see BinkPNode.network_id.
    network_id = SelectField('BinkP Network', coerce=int, validators=[Optional()])
    notes = TextAreaField('Notes', validators=[Optional()])
    submit = SubmitField('Save Node')


class HubIdentityForm(FlaskForm):
    """A distinct echomail/QWK hub identity this install operates -- see
    models.HubIdentity. Most sysops only ever have the one default row
    created automatically by the multi-hub-identity migration and never
    see this form; it exists for sysops who run more than one real hub
    network (own zone:net, own QWK hub ID, own downstream node pool)."""
    name = StringField('Name', validators=[DataRequired(), Length(max=100)])
    slug = StringField('URL slug (e.g. mynet)',
                       validators=[DataRequired(), Length(max=50),
                                  Regexp(r'^[a-z0-9][a-z0-9-]*$',
                                         message='Lowercase letters, digits, and hyphens only.')])
    qwk_hub_id = StringField('QWK Hub ID (e.g. ANET)',
                             validators=[Optional(), Length(max=16)])
    binkp_zone = IntegerField('BinkP Zone', validators=[Optional(), NumberRange(min=1)])
    binkp_net = IntegerField('BinkP Net', validators=[Optional(), NumberRange(min=1)])
    binkp_hub_node = IntegerField('BinkP Hub Node #', default=1,
                                  validators=[Optional(), NumberRange(min=1)])
    binkp_domain = StringField('FTN Domain Suffix (e.g. anet)',
                               validators=[Optional(), Length(max=8)])
    nodelist_sysop = StringField('Nodelist Sysop Name', validators=[Optional(), Length(max=100)])
    nodelist_location = StringField('Nodelist Location', validators=[Optional(), Length(max=100)])
    nodelist_phone = StringField('Nodelist Phone', validators=[Optional(), Length(max=50)])
    nodelist_speed = IntegerField('Nodelist Speed', default=115200,
                                  validators=[Optional(), NumberRange(min=300)])
    # Starts unchecked -- same reasoning as the seeded default identity
    # (see _seed_default_hub_identity in web_app.py): a freshly created
    # identity shouldn't look live until the sysop has actually
    # confirmed its zone:net/QWK hub ID are correct and deliberately
    # flips it on.
    is_active = BooleanField('Active', default=False)
    is_default = BooleanField('Default identity')
    submit = SubmitField('Save Hub Identity')


class QWKNodeForm(FlaskForm):
    # Real gap found in a full echomail-subsystem audit: the self-service
    # QWK node application API (web/qwk_hub.py's apply endpoint) already
    # validates packet_id against ^[A-Z0-9]{2,8}$ specifically because it
    # flows unvalidated into filesystem paths (ensure_node_dir(), the FTP
    # server's per-node home dir) -- this admin form had no such
    # constraint, just Length(max=8), so a sysop-entered (or an approved-
    # request-derived) packet_id containing e.g. "../" could escape
    # data_dir/qwk-hub/.
    packet_id = StringField('Packet ID (2-8 chars, A-Z/0-9 only, e.g. MYNODE)',
                            validators=[DataRequired(), Length(min=2, max=8),
                                       Regexp(r'^[A-Za-z0-9]+$',
                                             message='Packet ID must be letters and digits only.')])
    name = StringField('BBS Name', validators=[DataRequired(), Length(max=100)])
    sysop = StringField('Sysop Name', validators=[Optional(), Length(max=100)])
    email = StringField('Sysop Email', validators=[Optional(), Length(max=200)])
    # Optional, not DataRequired -- see BinkPNodeForm.password above for
    # why (same bug, same fix, same reasoning).
    password = PasswordField('Download Password', validators=[Optional(), Length(max=255)])
    is_active = BooleanField('Active', default=True)
    # See BinkPNodeForm.hub_identity_id above -- same pattern.
    hub_identity_id = SelectField('Hub Identity', coerce=int, validators=[Optional()])
    notes = TextAreaField('Notes', validators=[Optional()])
    submit = SubmitField('Save Node')


def _populate_identity_choices(form):
    """Fill in a form's hub_identity_id SelectField with every active
    HubIdentity, defaulting the selection to the install's default
    identity. Shared by BinkPNodeForm/QWKNodeForm's new/edit routes."""
    identities = HubIdentity.query.filter_by(is_active=True).order_by(HubIdentity.name).all()
    form.hub_identity_id.choices = [(i.id, i.name) for i in identities]
    if form.hub_identity_id.data in (None, 0, ''):
        default = HubIdentity.query.filter_by(is_default=True).first()
        if default:
            form.hub_identity_id.data = default.id


def _populate_network_choices(form):
    """Fill in BinkPNodeForm's network_id SelectField with every binkp
    EchomailNetwork row, defaulting to the self-hub network under
    whichever hub_identity_id the form currently has selected (see
    routing.self_hub_binkp_network) when that's unambiguous. A blank
    '(auto)' choice is always first so a sysop can defer back to the
    hub_identity-based fallback in binkp_server.py rather than being
    forced to guess when it genuinely IS ambiguous."""
    from ..models import EchomailNetwork
    from ..echomail.routing import self_hub_binkp_network
    networks = (EchomailNetwork.query
               .filter_by(network_type='binkp')
               .order_by(EchomailNetwork.name).all())
    form.network_id.choices = [(0, '(auto -- resolve from hub identity)')] + \
        [(n.id, n.name) for n in networks]
    if form.network_id.data in (None, 0, ''):
        guess = self_hub_binkp_network(form.hub_identity_id.data)
        if guess:
            form.network_id.data = guess.id


# ---------------------------------------------------------------------------
# Hub overview
# ---------------------------------------------------------------------------

@hub_admin_bp.route('/')
@login_required
@_admin_required
def index():
    from ..models import ScheduledEvent, HatchQueue
    from .events_admin import _row_view
    binkp_nodes     = BinkPNode.query.order_by(BinkPNode.ftn_address).all()
    qwk_nodes       = QWKNode.query.order_by(QWKNode.packet_id).all()
    pending_hold    = BinkPHoldQueue.query.filter_by(status='pending').count()
    pending_requests = QWKNodeRequest.query.filter_by(status='pending').count()
    nodelist_ev_row = ScheduledEvent.query.filter_by(
        handler_key='hub_generate_nodelist').first()
    nodelist_event  = _row_view(nodelist_ev_row) if nodelist_ev_row else None
    hatch_pending   = HatchQueue.query.filter_by(status='pending').count()
    hatch_failed    = HatchQueue.query.filter_by(status='failed').count()

    identities      = HubIdentity.query.order_by(HubIdentity.name).all()
    join_identity   = _resolve_admin_identity(request.args.get('join_identity'))
    join_cfg        = NetworkJoinConfig.get(hub_identity_id=join_identity.id)
    pending_join_requests = NetworkJoinRequest.query.filter_by(status='pending').count()
    from ..echomail.network_join import list_txt_members, join_dir_for_identity
    join_txt_members = []
    if join_cfg.infopack_filename:
        join_zip_path = os.path.join(
            join_dir_for_identity(current_app.config, join_identity),
            join_cfg.infopack_filename)
        join_txt_members = list_txt_members(join_zip_path)
    gen_tab = request.args.get('gen_tab', 'nodelist')
    if gen_tab not in ('nodelist', 'qwk', 'tic', 'join'):
        gen_tab = 'nodelist'
    return render_template(
        'echomail/admin/hub/index.html',
        binkp_nodes=binkp_nodes,
        qwk_nodes=qwk_nodes,
        pending_hold=pending_hold,
        pending_requests=pending_requests,
        nodelist_event=nodelist_event,
        hatch_pending=hatch_pending,
        hatch_failed=hatch_failed,
        identities=identities,
        join_identity=join_identity,
        join_cfg=join_cfg,
        pending_join_requests=pending_join_requests,
        join_txt_members=join_txt_members,
        gen_tab=gen_tab,
    )


@hub_admin_bp.route('/nodelist/generate-now', methods=['POST'])
@login_required
@_admin_required
def nodelist_generate_now():
    """Manually trigger nodelist generation right now (same handler the
    scheduler calls) -- runs synchronously, same as events_admin's
    "Run now" button."""
    from ..events.runner import fire
    from ..models import ScheduledEvent
    event = ScheduledEvent.query.filter_by(
        handler_key='hub_generate_nodelist').first()
    if event is None:
        flash('No nodelist-generation event is configured.', 'danger')
        return redirect(url_for('hub_admin.index'))
    ok, out = fire(current_app._get_current_object(), event.id)
    web_log_activity(current_user.id, 'hub_nodelist_generated',
                     details=('ok: ' if ok else 'failed: ') + out[:150])
    flash(('Nodelist generated: ' if ok else 'Nodelist generation failed: ') + out,
          'success' if ok else 'danger')
    return redirect(url_for('hub_admin.index'))


# ---------------------------------------------------------------------------
# Hub identity management
#
# Most installs have exactly one HubIdentity (created automatically by
# the multi-hub-identity migration -- see _default_hub_identity_id in
# models.py) and sysops never need to visit these screens at all. This
# CRUD exists for sysops who run more than one real hub network, each
# with its own zone:net, QWK hub ID, downstream node pool, nodelist, and
# join form.
# ---------------------------------------------------------------------------

@hub_admin_bp.route('/identities/')
@login_required
@_admin_required
def hub_identities():
    identities = HubIdentity.query.order_by(HubIdentity.name).all()
    return render_template('echomail/admin/hub/hub_identities.html', identities=identities)


@hub_admin_bp.route('/identities/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_hub_identity():
    form = HubIdentityForm()
    if form.validate_on_submit():
        slug = form.slug.data.strip().lower()
        if HubIdentity.query.filter_by(slug=slug).first():
            flash('That URL slug is already in use by another hub identity.', 'danger')
            return render_template('echomail/admin/hub/hub_identity_form.html',
                                   form=form, identity=None)
        identity = HubIdentity(
            name=form.name.data.strip(),
            slug=slug,
            qwk_hub_id=(form.qwk_hub_id.data or '').strip().upper() or None,
            binkp_zone=form.binkp_zone.data,
            binkp_net=form.binkp_net.data,
            binkp_hub_node=form.binkp_hub_node.data or 1,
            binkp_domain=(form.binkp_domain.data or '').strip().lower() or None,
            nodelist_sysop=(form.nodelist_sysop.data or '').strip() or None,
            nodelist_location=(form.nodelist_location.data or '').strip() or None,
            nodelist_phone=(form.nodelist_phone.data or '').strip() or None,
            nodelist_speed=form.nodelist_speed.data or 115200,
            is_active=form.is_active.data,
            is_default=False,
        )
        db.session.add(identity)
        db.session.commit()
        if form.is_default.data:
            _set_default_hub_identity(identity)
        web_log_activity(current_user.id, 'hub_identity_added',
                         details=f'{identity.name} ({identity.slug})')
        flash(f'Hub identity {identity.name!r} created.', 'success')
        return redirect(url_for('hub_admin.hub_identities'))
    return render_template('echomail/admin/hub/hub_identity_form.html',
                           form=form, identity=None)


@hub_admin_bp.route('/identities/<int:identity_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_hub_identity(identity_id):
    identity = HubIdentity.query.get_or_404(identity_id)
    form = HubIdentityForm(obj=identity)
    if request.method == 'GET':
        form.is_default.data = identity.is_default
    if form.validate_on_submit():
        slug = form.slug.data.strip().lower()
        existing = HubIdentity.query.filter(
            HubIdentity.slug == slug, HubIdentity.id != identity.id).first()
        if existing:
            flash('That URL slug is already in use by another hub identity.', 'danger')
            return render_template('echomail/admin/hub/hub_identity_form.html',
                                   form=form, identity=identity)
        identity.name = form.name.data.strip()
        identity.slug = slug
        identity.qwk_hub_id = (form.qwk_hub_id.data or '').strip().upper() or None
        identity.binkp_zone = form.binkp_zone.data
        identity.binkp_net = form.binkp_net.data
        identity.binkp_hub_node = form.binkp_hub_node.data or 1
        identity.binkp_domain = (form.binkp_domain.data or '').strip().lower() or None
        identity.nodelist_sysop = (form.nodelist_sysop.data or '').strip() or None
        identity.nodelist_location = (form.nodelist_location.data or '').strip() or None
        identity.nodelist_phone = (form.nodelist_phone.data or '').strip() or None
        identity.nodelist_speed = form.nodelist_speed.data or 115200
        identity.is_active = form.is_active.data
        db.session.commit()
        if form.is_default.data and not identity.is_default:
            _set_default_hub_identity(identity)
        web_log_activity(current_user.id, 'hub_identity_edited',
                         details=f'{identity.name} ({identity.slug})')
        flash(f'Hub identity {identity.name!r} updated.', 'success')
        return redirect(url_for('hub_admin.hub_identities'))
    return render_template('echomail/admin/hub/hub_identity_form.html',
                           form=form, identity=identity)


_set_default_hub_identity = hub_ops.set_default_identity


@hub_admin_bp.route('/identities/<int:identity_id>/set-default', methods=['POST'])
@login_required
@_admin_required
def set_default_hub_identity(identity_id):
    identity = HubIdentity.query.get_or_404(identity_id)
    _set_default_hub_identity(identity)
    web_log_activity(current_user.id, 'hub_identity_set_default',
                     details=f'{identity.name} ({identity.slug})')
    flash(f'{identity.name!r} is now the default hub identity.', 'success')
    return redirect(url_for('hub_admin.hub_identities'))


@hub_admin_bp.route('/identities/<int:identity_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_hub_identity(identity_id):
    identity = HubIdentity.query.get_or_404(identity_id)
    name, slug = identity.name, identity.slug
    try:
        hub_ops.delete_identity(identity)
    except hub_ops.HubOpError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('hub_admin.hub_identities'))
    web_log_activity(current_user.id, 'hub_identity_deleted',
                     details=f'{name} ({slug})')
    flash(f'Hub identity {name!r} deleted.', 'success')
    return redirect(url_for('hub_admin.hub_identities'))


# ---------------------------------------------------------------------------
# BinkP node management
# ---------------------------------------------------------------------------

@hub_admin_bp.route('/binkp/')
@login_required
@_admin_required
def binkp_nodes():
    nodes = BinkPNode.query.order_by(BinkPNode.ftn_address).all()
    identity_count = HubIdentity.query.count()
    binkp_network_count = EchomailNetwork.query.filter_by(network_type='binkp').count()
    return render_template('echomail/admin/hub/binkp_nodes.html', nodes=nodes,
                           identity_count=identity_count,
                           binkp_network_count=binkp_network_count)


@hub_admin_bp.route('/binkp/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_binkp_node():
    form = BinkPNodeForm()
    _populate_identity_choices(form)
    _populate_network_choices(form)
    if form.validate_on_submit():
        if not form.password.data:
            flash('Session password is required when creating a new node.', 'danger')
            return render_template('echomail/admin/hub/binkp_node_form.html',
                                   form=form, node=None)
        # Point-notation-aware duplicate check -- a plain exact-string
        # filter_by() would miss that "21:3/100" and "21:3/100.0" name
        # the same real address, matching the normalization already
        # applied to connection-time hub/peer matching (binkp_server.py)
        # after a real hub-recognition bug there (v1.1.53). Without
        # this, an admin could create two BinkPNode rows for the same
        # address just by typing the point suffix differently.
        existing = hub_ops.find_binkp_node(form.ftn_address.data)
        if existing:
            flash('A node with that FTN address already exists.', 'danger')
            return render_template('echomail/admin/hub/binkp_node_form.html',
                                   form=form, node=None)
        node = BinkPNode(
            name=form.name.data.strip(),
            ftn_address=form.ftn_address.data.strip(),
            password=form.password.data,
            sysop=form.sysop.data.strip() or None,
            system_name=form.system_name.data.strip() or None,
            location=form.location.data.strip() or None,
            email=form.email.data.strip() or None,
            phone=form.phone.data.strip() or None,
            baud=form.baud.data or 115200,
            is_active=form.is_active.data,
            hub_identity_id=form.hub_identity_id.data or None,
            network_id=form.network_id.data or None,
            binkp_host=(form.binkp_host.data or '').strip() or None,
            binkp_port=form.binkp_port.data or 24554,
            binkp_tls=form.binkp_tls.data,
            compress_outbound=form.compress_outbound.data,
            poll_interval_minutes=form.poll_interval_minutes.data or None,
            notes=form.notes.data.strip() or None,
        )
        db.session.add(node)
        db.session.commit()
        web_log_activity(current_user.id, 'hub_binkp_node_added',
                         details=f'{node.name} ({node.ftn_address})')
        flash(f'Node {node.ftn_address} created.', 'success')
        return redirect(url_for('hub_admin.binkp_node_detail', node_id=node.id))
    return render_template('echomail/admin/hub/binkp_node_form.html',
                           form=form, node=None)


@hub_admin_bp.route('/binkp/<int:node_id>')
@login_required
@_admin_required
def binkp_node_detail(node_id):
    node = BinkPNode.query.get_or_404(node_id)
    # Areas this node is subscribed to.
    subscribed_ids = {s.echo_area_id for s in node.subscriptions.all()}
    # All available areas for subscription picker.
    all_areas = (EchoArea.query
                 .join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
                 .filter(EchoArea.is_active == True)
                 .order_by(EchomailNetwork.name, EchoArea.tag)
                 .all())
    # Recent hold queue entries.
    hold_entries = (BinkPHoldQueue.query
                    .filter_by(node_id=node_id)
                    .order_by(BinkPHoldQueue.queued_at.desc())
                    .limit(50)
                    .all())
    pending_count = BinkPHoldQueue.query.filter_by(
        node_id=node_id, status='pending').count()
    binkp_networks = (EchomailNetwork.query
                      .filter_by(is_active=True, network_type='binkp')
                      .order_by(EchomailNetwork.name).all())
    # File-area subscriptions for this node -- keyed by peer_address
    # (a raw FTN-address string, not a BinkPNode FK) rather than a
    # dedicated FileAreaNode table; safe because BinkPNode.ftn_address
    # is unique=True and both this and FileFix's own node-matching
    # (filefix.py) already treat the address as the shared identity.
    file_subscribed_ids = {
        s.file_area_id for s in
        FileEchoSubscription.query.filter_by(peer_address=node.ftn_address).all()}
    all_file_areas = FileArea.query.filter_by(is_active=True).order_by(FileArea.tag).all()
    from ..echomail.binkp import resolve_outbound_dir
    outbound_dir = resolve_outbound_dir(
        current_app.config.get('DATA_DIR') or 'data', node.ftn_address)
    return render_template(
        'echomail/admin/hub/binkp_node_detail.html',
        node=node,
        subscribed_ids=subscribed_ids,
        all_areas=all_areas,
        hold_entries=hold_entries,
        pending_count=pending_count,
        binkp_networks=binkp_networks,
        file_subscribed_ids=file_subscribed_ids,
        all_file_areas=all_file_areas,
        outbound_dir=outbound_dir,
    )


@hub_admin_bp.route('/binkp/<int:node_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_binkp_node(node_id):
    node = BinkPNode.query.get_or_404(node_id)
    form = BinkPNodeForm(obj=node)
    _populate_identity_choices(form)
    _populate_network_choices(form)
    if form.validate_on_submit():
        node.name = form.name.data.strip()
        node.ftn_address = form.ftn_address.data.strip()
        if form.password.data:
            node.password = form.password.data
        node.sysop = form.sysop.data.strip() or None
        node.system_name = form.system_name.data.strip() or None
        node.location = form.location.data.strip() or None
        node.email = form.email.data.strip() or None
        node.phone = form.phone.data.strip() or None
        node.baud = form.baud.data or 115200
        node.is_active = form.is_active.data
        node.hub_identity_id = form.hub_identity_id.data or None
        node.network_id = form.network_id.data or None
        node.binkp_host = (form.binkp_host.data or '').strip() or None
        node.binkp_port = form.binkp_port.data or 24554
        node.binkp_tls = form.binkp_tls.data
        node.compress_outbound = form.compress_outbound.data
        node.poll_interval_minutes = form.poll_interval_minutes.data or None
        node.notes = form.notes.data.strip() or None
        db.session.commit()
        web_log_activity(current_user.id, 'hub_binkp_node_edited',
                         details=f'{node.name} ({node.ftn_address})')
        flash('Node updated.', 'success')
        return redirect(url_for('hub_admin.binkp_node_detail', node_id=node.id))
    return render_template('echomail/admin/hub/binkp_node_form.html',
                           form=form, node=node)


@hub_admin_bp.route('/binkp/<int:node_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_binkp_node(node_id):
    node = BinkPNode.query.get_or_404(node_id)
    ftn_address, name = node.ftn_address, node.name
    db.session.delete(node)
    db.session.commit()
    web_log_activity(current_user.id, 'hub_binkp_node_deleted',
                     details=f'{name} ({ftn_address})')
    flash(f'Node {ftn_address} deleted.', 'success')
    return redirect(url_for('hub_admin.binkp_nodes'))


@hub_admin_bp.route('/binkp/<int:node_id>/poll', methods=['POST'])
@login_required
@_admin_required
def poll_binkp_node(node_id):
    """Trigger an immediate hub-initiated poll of a downstream node
    (dial out and push its hold queue now) -- mirrors
    echomail_admin.poll_now() for upstream networks. Runs in a
    background thread so the request doesn't block on the connection."""
    node = BinkPNode.query.get_or_404(node_id)
    if not (node.binkp_host or '').strip():
        flash(f'{node.name} has no BinkP host configured -- it can only '
              f'poll in, not be dialed out to. Set a host on the node '
              f'edit form first.', 'warning')
        return redirect(url_for('hub_admin.binkp_node_detail', node_id=node.id))

    app = current_app._get_current_object()

    def run():
        from ..echomail.poller import poll_node_now
        try:
            poll_node_now(app, node_id)
        except Exception as exc:
            app.logger.error("Manual node poll error: %s", exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    web_log_activity(current_user.id, 'hub_binkp_node_polled',
                     details=f'{node.name} ({node.ftn_address})')
    flash(f'Poll of {node.name} triggered — check poll logs for results.', 'info')
    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node.id))


@hub_admin_bp.route('/binkp/<int:node_id>/subscribe', methods=['POST'])
@login_required
@_admin_required
def binkp_subscribe(node_id):
    """Add or remove area subscriptions for a BinkP node."""
    node = BinkPNode.query.get_or_404(node_id)
    area_id = request.form.get('area_id', type=int)
    action = request.form.get('action', 'subscribe')
    if not area_id:
        abort(400)
    area = EchoArea.query.get_or_404(area_id)

    # Cross-tenant guard: same check qwk_subscribe() already has, but was
    # missing here -- a real gap found in a full InterBBS-admin audit.
    # A node's hub_identity_id scopes its inbound BinkP auth and outbound
    # sender-stamping (see BinkPNode.hub_identity_id's own comment), but
    # nothing stopped an admin from subscribing it to an EchoArea whose
    # network belongs to a DIFFERENT hub identity anyway -- and the
    # tosser (toss_message/toss_area_messages) honors EchoAreaNode rows
    # with no hub-identity filter at all, so the node would then actually
    # receive that other identity's echomail on the next poll. Areas with
    # no identity of their own (hub_identity_id NULL, pre-migration data)
    # are identity-agnostic and always allowed, same as the QWK version.
    if action == 'subscribe':
        try:
            if hub_ops.subscribe_echo(node, area):
                flash(f'Subscribed {node.ftn_address} to {area.tag}.', 'success')
        except hub_ops.HubOpError as exc:
            flash(str(exc), 'danger')
    elif action == 'unsubscribe':
        if hub_ops.unsubscribe_echo(node, area):
            flash(f'Unsubscribed {node.ftn_address} from {area.tag}.', 'success')

    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))


@hub_admin_bp.route('/binkp/<int:node_id>/subscribe-all', methods=['POST'])
@login_required
@_admin_required
def binkp_subscribe_all(node_id):
    """Subscribe a node to every active area on the selected network(s)
    in one click, instead of clicking Subscribe once per area. Mirrors
    qwk_subscribe_all() -- BinkP had no bulk-subscribe at all before
    this, only one-at-a-time via binkp_subscribe()."""
    node = BinkPNode.query.get_or_404(node_id)
    network_ids = request.form.getlist('network_ids', type=int)
    if not network_ids:
        flash('Pick at least one network before subscribing to all its areas.', 'danger')
        return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))

    already = {s.echo_area_id for s in node.subscriptions.all()}
    area_q = (EchoArea.query
             .join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
             .filter(EchoArea.is_active == True,
                     EchomailNetwork.network_type == 'binkp',
                     EchomailNetwork.id.in_(network_ids)))
    if node.hub_identity_id is not None:
        # Same-identity-only, matching binkp_subscribe()'s single-area
        # guard and qwk_subscribe_all()'s own identical filter -- a node
        # has no business bulk-receiving areas that belong to a
        # different hub identity's network. Networks with no identity
        # set (hub_identity_id NULL, a pre-migration edge case) are
        # treated as identity-agnostic and always included.
        area_q = area_q.filter(db.or_(
            EchomailNetwork.hub_identity_id == node.hub_identity_id,
            EchomailNetwork.hub_identity_id.is_(None)))
    areas = area_q.order_by(EchoArea.tag).all()
    added = 0
    for area in areas:
        if area.id in already:
            continue
        db.session.add(EchoAreaNode(node_id=node_id, echo_area_id=area.id))
        added += 1
    if added:
        db.session.commit()
        flash(f'Subscribed {node.ftn_address} to {added} area(s).', 'success')
    else:
        flash(f'{node.ftn_address} is already subscribed to every area on the selected network(s).', 'info')
    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))


@hub_admin_bp.route('/binkp/<int:node_id>/file-subscribe', methods=['POST'])
@login_required
@_admin_required
def binkp_file_subscribe(node_id):
    """Add or remove FILE area subscriptions for a BinkP node -- the
    file-area counterpart to binkp_subscribe() above. Real gap found:
    a sysop could see message-area subscriptions per node and
    add/remove them, but had no equivalent for file areas at all --
    only a disconnected, node-agnostic flat list at admin.file_echo_subs.
    Keyed by peer_address (see binkp_node_detail()'s own comment on
    why no FileAreaNode FK table was needed)."""
    node = BinkPNode.query.get_or_404(node_id)
    area_id = request.form.get('area_id', type=int)
    action = request.form.get('action', 'subscribe')
    if not area_id:
        abort(400)
    area = FileArea.query.get_or_404(area_id)

    if action == 'subscribe':
        existing = FileEchoSubscription.query.filter_by(
            file_area_id=area_id, peer_address=node.ftn_address).first()
        if not existing:
            db.session.add(FileEchoSubscription(
                file_area_id=area_id, peer_address=node.ftn_address))
            db.session.commit()
            flash(f'Subscribed {node.ftn_address} to file area {area.tag}.', 'success')
    elif action == 'unsubscribe':
        row = FileEchoSubscription.query.filter_by(
            file_area_id=area_id, peer_address=node.ftn_address).first()
        if row:
            db.session.delete(row)
            db.session.commit()
            flash(f'Unsubscribed {node.ftn_address} from file area {area.tag}.', 'success')

    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))


@hub_admin_bp.route('/binkp/<int:node_id>/file-subscribe-all', methods=['POST'])
@login_required
@_admin_required
def binkp_file_subscribe_all(node_id):
    """Subscribe a node to every active file area in one click --
    file-area counterpart to binkp_subscribe_all(). No network scoping
    needed (unlike the echo-area version): FileArea isn't necessarily
    tied to a single echomail network the way EchoArea is."""
    node = BinkPNode.query.get_or_404(node_id)
    already = {s.file_area_id for s in
              FileEchoSubscription.query.filter_by(peer_address=node.ftn_address).all()}
    areas = FileArea.query.filter_by(is_active=True).all()
    added = 0
    for area in areas:
        if area.id in already:
            continue
        db.session.add(FileEchoSubscription(
            file_area_id=area.id, peer_address=node.ftn_address))
        added += 1
    if added:
        db.session.commit()
        flash(f'Subscribed {node.ftn_address} to {added} file area(s).', 'success')
    else:
        flash(f'{node.ftn_address} is already subscribed to every active file area.', 'info')
    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))


@hub_admin_bp.route('/binkp/<int:node_id>/catchup', methods=['POST'])
@login_required
@_admin_required
def binkp_catchup(node_id):
    """Queue all existing messages in a subscribed area for this node."""
    node = BinkPNode.query.get_or_404(node_id)
    area_id = request.form.get('area_id', type=int)
    if area_id:
        from ..echomail.tosser import toss_area_messages
        n = toss_area_messages(area_id, node_id=node_id)
        flash(f'Queued {n} message(s) from area backlog for {node.ftn_address}.', 'success')
    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))


@hub_admin_bp.route('/binkp/<int:node_id>/flush', methods=['POST'])
@login_required
@_admin_required
def binkp_flush_queue(node_id):
    """Clear the pending hold queue for a node."""
    node = BinkPNode.query.get_or_404(node_id)
    deleted = (BinkPHoldQueue.query
               .filter_by(node_id=node_id, status='pending')
               .delete())
    db.session.commit()
    flash(f'Flushed {deleted} pending hold-queue entries for {node.ftn_address}.', 'success')
    return redirect(url_for('hub_admin.binkp_node_detail', node_id=node_id))


# ---------------------------------------------------------------------------
# QWK node management
# ---------------------------------------------------------------------------

@hub_admin_bp.route('/qwk/')
@login_required
@_admin_required
def qwk_nodes():
    nodes = QWKNode.query.order_by(QWKNode.packet_id).all()
    identity_count = HubIdentity.query.count()
    return render_template('echomail/admin/hub/qwk_nodes.html', nodes=nodes,
                           identity_count=identity_count)


@hub_admin_bp.route('/qwk/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_qwk_node():
    form = QWKNodeForm()
    _populate_identity_choices(form)
    if form.validate_on_submit():
        if not form.password.data:
            flash('Download password is required when creating a new node.', 'danger')
            return render_template('echomail/admin/hub/qwk_node_form.html',
                                   form=form, node=None)
        pid = form.packet_id.data.strip().upper()
        if QWKNode.query.filter_by(packet_id=pid).first():
            flash('A node with that Packet ID already exists.', 'danger')
            return render_template('echomail/admin/hub/qwk_node_form.html',
                                   form=form, node=None)
        node = QWKNode(
            packet_id=pid,
            name=form.name.data.strip(),
            sysop=form.sysop.data.strip() or None,
            email=form.email.data.strip() or None,
            password=form.password.data,
            is_active=form.is_active.data,
            hub_identity_id=form.hub_identity_id.data or None,
            notes=form.notes.data.strip() or None,
        )
        db.session.add(node)
        db.session.commit()
        web_log_activity(current_user.id, 'hub_qwk_node_added',
                         details=f'{pid} ({node.name})')
        flash(f'QWK node {pid} created.', 'success')
        return redirect(url_for('hub_admin.qwk_node_detail', node_id=node.id))
    return render_template('echomail/admin/hub/qwk_node_form.html',
                           form=form, node=None)


@hub_admin_bp.route('/qwk/<int:node_id>')
@login_required
@_admin_required
def qwk_node_detail(node_id):
    node = QWKNode.query.get_or_404(node_id)
    subscriptions = (QWKNodeLastSent.query
                     .filter_by(node_id=node_id)
                     .join(EchoArea, QWKNodeLastSent.echo_area_id == EchoArea.id)
                     .order_by(EchoArea.tag)
                     .all())
    subscribed_area_ids = {s.echo_area_id for s in subscriptions}
    all_areas = (EchoArea.query
                 .join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
                 .filter(EchoArea.is_active == True)
                 .order_by(EchomailNetwork.name, EchoArea.tag)
                 .all())
    # Assign conference numbers for display (1-based).
    conf_map = {s.echo_area_id: s.conf_number for s in subscriptions}
    qwk_networks = (EchomailNetwork.query
                    .filter_by(is_active=True, network_type='qwk')
                    .order_by(EchomailNetwork.name).all())
    return render_template(
        'echomail/admin/hub/qwk_node_detail.html',
        node=node,
        subscriptions=subscriptions,
        subscribed_area_ids=subscribed_area_ids,
        all_areas=all_areas,
        conf_map=conf_map,
        qwk_networks=qwk_networks,
    )


@hub_admin_bp.route('/qwk/<int:node_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_qwk_node(node_id):
    node = QWKNode.query.get_or_404(node_id)
    form = QWKNodeForm(obj=node)
    _populate_identity_choices(form)
    if form.validate_on_submit():
        pid = form.packet_id.data.strip().upper()
        conflict = QWKNode.query.filter(
            QWKNode.packet_id == pid, QWKNode.id != node_id).first()
        if conflict:
            flash('Another node already uses that Packet ID.', 'danger')
            return render_template('echomail/admin/hub/qwk_node_form.html',
                                   form=form, node=node)
        node.packet_id = pid
        node.name = form.name.data.strip()
        node.sysop = form.sysop.data.strip() or None
        node.email = form.email.data.strip() or None
        if form.password.data:
            node.password = form.password.data
        node.is_active = form.is_active.data
        node.hub_identity_id = form.hub_identity_id.data or None
        node.notes = form.notes.data.strip() or None
        db.session.commit()
        web_log_activity(current_user.id, 'hub_qwk_node_edited',
                         details=f'{node.packet_id} ({node.name})')
        flash('QWK node updated.', 'success')
        return redirect(url_for('hub_admin.qwk_node_detail', node_id=node.id))
    return render_template('echomail/admin/hub/qwk_node_form.html',
                           form=form, node=node)


@hub_admin_bp.route('/qwk/<int:node_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_qwk_node(node_id):
    node = QWKNode.query.get_or_404(node_id)
    packet_id, name = node.packet_id, node.name
    db.session.delete(node)
    db.session.commit()
    web_log_activity(current_user.id, 'hub_qwk_node_deleted',
                     details=f'{packet_id} ({name})')
    flash(f'QWK node {packet_id} deleted.', 'success')
    return redirect(url_for('hub_admin.qwk_nodes'))


def _qwk_conf_number_for(node_id, area):
    """See hub_ops.qwk_conf_number_for."""
    return hub_ops.qwk_conf_number_for(node_id, area, current_app.logger)


@hub_admin_bp.route('/qwk/<int:node_id>/subscribe', methods=['POST'])
@login_required
@_admin_required
def qwk_subscribe(node_id):
    """Add or remove echo area subscriptions for a QWK node."""
    node = QWKNode.query.get_or_404(node_id)
    area_id = request.form.get('area_id', type=int)
    action = request.form.get('action', 'subscribe')
    if not area_id:
        abort(400)
    area = EchoArea.query.get_or_404(area_id)

    if (action == 'subscribe' and node.hub_identity_id is not None
            and area.network.hub_identity_id is not None
            and area.network.hub_identity_id != node.hub_identity_id):
        flash(f'{area.tag} belongs to a different hub identity than '
              f'{node.packet_id} -- refusing to cross-subscribe.', 'danger')
        return redirect(url_for('hub_admin.qwk_node_detail', node_id=node_id))

    if action == 'subscribe':
        existing = QWKNodeLastSent.query.filter_by(
            node_id=node_id, echo_area_id=area_id).first()
        if not existing:
            conf_num = _qwk_conf_number_for(node_id, area)
            db.session.add(QWKNodeLastSent(
                node_id=node_id,
                echo_area_id=area_id,
                conf_number=conf_num,
            ))
            db.session.commit()
            flash(f'Subscribed {node.packet_id} to {area.tag} (conf #{conf_num}).', 'success')
    elif action == 'unsubscribe':
        row = QWKNodeLastSent.query.filter_by(
            node_id=node_id, echo_area_id=area_id).first()
        if row:
            db.session.delete(row)
            db.session.commit()
            flash(f'Unsubscribed {node.packet_id} from {area.tag}.', 'success')

    return redirect(url_for('hub_admin.qwk_node_detail', node_id=node_id))


@hub_admin_bp.route('/qwk/<int:node_id>/subscribe-all', methods=['POST'])
@login_required
@_admin_required
def qwk_subscribe_all(node_id):
    """Subscribe a node to every active area on QWK-transport networks in
    one click, instead of clicking Subscribe once per area. Scoped to
    QWK-type networks specifically -- a QWK node has no business
    receiving areas that only exist on a BinkP-only network.

    `network_ids` (checkbox values, one or more) further scopes this to
    specific QWK networks -- without it, this used to sweep in every
    QWK network on the install at once (confirmed real: a sysop running
    more than one QWK network had no way to add just one node's home
    network without also pulling in every other QWK network's areas)."""
    node = QWKNode.query.get_or_404(node_id)
    network_ids = request.form.getlist('network_ids', type=int)
    if not network_ids:
        flash('Pick at least one network before subscribing to all its areas.', 'danger')
        return redirect(url_for('hub_admin.qwk_node_detail', node_id=node_id))

    already = {s.echo_area_id for s in
              QWKNodeLastSent.query.filter_by(node_id=node_id).all()}
    area_q = (EchoArea.query
             .join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
             .filter(EchoArea.is_active == True,
                     EchomailNetwork.network_type == 'qwk',
                     EchomailNetwork.id.in_(network_ids)))
    if node.hub_identity_id is not None:
        # Same-identity-only, matching qwk_subscribe()'s single-area
        # guard -- a node has no business receiving areas that belong
        # to a different hub identity's network. Networks with no
        # identity set (hub_identity_id NULL, a pre-migration edge
        # case) are treated as identity-agnostic and always included.
        area_q = area_q.filter(db.or_(
            EchomailNetwork.hub_identity_id == node.hub_identity_id,
            EchomailNetwork.hub_identity_id.is_(None)))
    areas = area_q.order_by(EchoArea.tag).all()
    added = 0
    for area in areas:
        if area.id in already:
            continue
        db.session.add(QWKNodeLastSent(
            node_id=node_id, echo_area_id=area.id,
            conf_number=_qwk_conf_number_for(node_id, area)))
        added += 1
    if added:
        db.session.commit()
        flash(f'Subscribed {node.packet_id} to {added} area(s).', 'success')
    else:
        flash(f'{node.packet_id} is already subscribed to every area on the selected network(s).', 'info')
    return redirect(url_for('hub_admin.qwk_node_detail', node_id=node_id))


@hub_admin_bp.route('/qwk/<int:node_id>/reset', methods=['POST'])
@login_required
@_admin_required
def qwk_reset_hwm(node_id):
    """Reset the high-water mark for a specific area (node will re-receive all messages)."""
    QWKNode.query.get_or_404(node_id)
    area_id = request.form.get('area_id', type=int)
    if area_id:
        row = QWKNodeLastSent.query.filter_by(
            node_id=node_id, echo_area_id=area_id).first()
        if row:
            row.last_message_id = None
            db.session.commit()
            flash('High-water mark reset — node will receive all messages on next poll.', 'success')
    return redirect(url_for('hub_admin.qwk_node_detail', node_id=node_id))


@hub_admin_bp.route('/qwk/<int:node_id>/preview')
@login_required
@_admin_required
def qwk_preview(node_id):
    """Build the QWK packet this node would receive right now, and hand
    it back as a download -- diagnostic only. Deliberately does NOT call
    mark_qwk_sent(), so previewing never consumes the node's real
    unsent-message queue; the node's actual next download still
    includes everything shown here."""
    import io
    from flask import send_file
    from ..web.qwk_hub import _build_qwk_hub_packet
    from ..echomail.qwk_hub_ftp import resolve_hub_id

    node = QWKNode.query.get_or_404(node_id)
    packet_data, _new_hwm, total_msgs = _build_qwk_hub_packet(node)
    flash(f'Preview built: {total_msgs} message(s) -- this download does '
          f'NOT mark them as sent to {node.packet_id}.', 'info')
    filename = f'{resolve_hub_id(node)}-preview.QWK'
    return send_file(
        io.BytesIO(packet_data),
        mimetype='application/zip',
        as_attachment=True,
        download_name=filename,
    )


# ---------------------------------------------------------------------------
# Hold queue viewer
# ---------------------------------------------------------------------------

@hub_admin_bp.route('/holdqueue')
@login_required
@_admin_required
def hold_queue():
    page = request.args.get('page', 1, type=int)
    status = request.args.get('status', 'pending')
    node_id = request.args.get('node_id', type=int)

    q = BinkPHoldQueue.query
    if status in ('pending', 'sent', 'failed'):
        q = q.filter_by(status=status)
    if node_id:
        q = q.filter_by(node_id=node_id)
    entries = q.order_by(BinkPHoldQueue.queued_at.desc()).paginate(
        page=page, per_page=50, error_out=False)

    nodes = BinkPNode.query.order_by(BinkPNode.ftn_address).all()
    return render_template(
        'echomail/admin/hub/hold_queue.html',
        entries=entries,
        nodes=nodes,
        status=status,
        node_id=node_id,
    )


# ---------------------------------------------------------------------------
# QWK node self-registration requests
# ---------------------------------------------------------------------------

@hub_admin_bp.route('/qwk/requests')
@login_required
@_admin_required
def qwk_node_requests():
    """List all QWK node applications submitted from the BBS terminal."""
    # Real gap found in a full echomail-subsystem audit: unlike `reviewed`
    # below, `pending` had no cap at all -- fed by a public, unauthenticated
    # self-registration endpoint, so a spam/scan burst could grow this
    # list unbounded and slow the page down. Capped generously (well
    # above any realistic legitimate backlog) rather than the tight
    # 50 used for `reviewed`, since every pending item still needs a
    # sysop's actual decision -- silently hiding one would be worse than
    # the slow-page problem this fixes. Flash a warning if the cap is
    # ever actually hit, so a real backlog beyond it isn't invisible.
    pending_q = QWKNodeRequest.query.filter_by(status='pending')
    pending_count = pending_q.count()
    if pending_count > 500:
        flash(f'{pending_count} pending QWK node requests -- showing the '
              f'oldest 500. Review/clear some before more can be seen.',
              'warning')
    pending  = pending_q.order_by(QWKNodeRequest.created_at.asc()).limit(500).all()
    reviewed = (QWKNodeRequest.query.filter(QWKNodeRequest.status != 'pending')
                .order_by(QWKNodeRequest.reviewed_at.desc()).limit(50).all())
    return render_template('echomail/admin/hub/qwk_node_requests.html',
                           pending=pending, reviewed=reviewed)


@hub_admin_bp.route('/qwk/requests/<int:req_id>/approve', methods=['POST'])
@login_required
@_admin_required
def approve_qwk_request(req_id):
    """Approve a pending QWK node request — auto-creates the QWKNode record."""
    import secrets, string, datetime
    req = QWKNodeRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        flash('Request is no longer pending.', 'warning')
        return redirect(url_for('hub_admin.qwk_node_requests'))

    pid = req.packet_id.upper()
    # Defense in depth: packet_id flows into filesystem paths
    # (ensure_node_dir(), the FTP server's per-node home dir) once this
    # becomes a real QWKNode -- re-validate here rather than trusting
    # whatever a request's own creation path already enforced (same
    # reasoning as the admin QWKNodeForm's own packet_id validator).
    import re as _re
    if not _re.match(r'^[A-Z0-9]{2,8}$', pid):
        flash(f'Packet ID {pid!r} is not valid (2-8 letters/digits only) '
              f'— deny this request.', 'danger')
        return redirect(url_for('hub_admin.qwk_node_requests'))
    if QWKNode.query.filter_by(packet_id=pid).first():
        flash(f'Packet ID {pid} is already taken — deny this request or edit first.', 'danger')
        return redirect(url_for('hub_admin.qwk_node_requests'))

    # Generate a random password (16 chars, alphanumeric)
    alphabet = string.ascii_letters + string.digits
    password = ''.join(secrets.choice(alphabet) for _ in range(16))

    node = QWKNode(
        packet_id=pid,
        name=req.bbs_name,
        sysop=req.sysop_name,
        email=req.email,
        password=password,
        is_active=True,
        hub_identity_id=req.hub_identity_id or _default_hub_identity_id(),
        notes=(f"Auto-created from node request #{req.id}. "
               f"BBS address: {req.bbs_address or 'not provided'}"),
    )
    db.session.add(node)
    db.session.flush()

    req.status             = 'approved'
    req.reviewed_at        = datetime.datetime.utcnow()
    req.reviewed_by        = current_user.username
    req.generated_password = password
    req.node_id            = node.id
    db.session.commit()

    web_log_activity(current_user.id, 'hub_qwk_request_approved',
                     details=f'{pid} ({req.bbs_name})')
    flash(f'Approved! QWK node {pid} created with auto-generated password. '
          f'Credentials will show in the applicant\'s BBS terminal.', 'success')
    return redirect(url_for('hub_admin.qwk_node_requests'))


@hub_admin_bp.route('/qwk/requests/<int:req_id>/deny', methods=['POST'])
@login_required
@_admin_required
def deny_qwk_request(req_id):
    """Deny a pending QWK node request with an optional reason."""
    import datetime
    req = QWKNodeRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        flash('Request is no longer pending.', 'warning')
        return redirect(url_for('hub_admin.qwk_node_requests'))

    reason = (request.form.get('reason') or '').strip()
    req.status      = 'denied'
    req.reviewed_at = datetime.datetime.utcnow()
    req.reviewed_by = current_user.username
    req.deny_reason = reason or None
    db.session.commit()
    web_log_activity(current_user.id, 'hub_qwk_request_denied',
                     details=f'{req.packet_id} ({req.bbs_name})')
    flash(f'Request from {req.bbs_name} ({req.packet_id}) denied.', 'info')
    return redirect(url_for('hub_admin.qwk_node_requests'))


# ---------------------------------------------------------------------------
# Network join form — public "apply to join this network" page config +
# application review queue. See anetbbs/web/network_join.py for the
# public-facing side.
# ---------------------------------------------------------------------------

def _join_archive_dir():
    return hub_ops.join_archive_dir(current_app)


_next_binkp_node_address = hub_ops.next_binkp_node_address


@hub_admin_bp.route('/join/config', methods=['POST'])
@login_required
@_admin_required
def join_config_save():
    identity = _resolve_admin_identity(request.form.get('hub_identity_id'))
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    cfg.enabled = bool(request.form.get('enabled'))
    cfg.network_name = (request.form.get('network_name') or '').strip()[:100]
    cfg.intro_text = (request.form.get('intro_text') or '').strip()
    zone_raw = (request.form.get('binkp_zone') or '').strip()
    net_raw = (request.form.get('binkp_net') or '').strip()
    cfg.binkp_zone = int(zone_raw) if zone_raw.isdigit() else None
    cfg.binkp_net = int(net_raw) if net_raw.isdigit() else None
    db.session.commit()
    web_log_activity(current_user.id, 'hub_join_config_changed',
                     details=f'identity {identity.name} ({identity.slug})')
    flash('Join form settings saved.', 'success')
    return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))


@hub_admin_bp.route('/join/upload', methods=['POST'])
@login_required
@_admin_required
def join_upload_infopack():
    import datetime
    from werkzeug.utils import secure_filename
    from ..echomail.network_join import (auto_pick_rules_member,
                                         extract_member_text, join_dir_for_identity)

    identity = _resolve_admin_identity(request.form.get('hub_identity_id'))

    f = request.files.get('infopack')
    if not f or not f.filename:
        flash('No file selected.', 'warning')
        return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))
    if not f.filename.lower().endswith('.zip'):
        flash('Infopack must be a .zip file.', 'danger')
        return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))

    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    original_name = f.filename
    stored_name = secure_filename(f.filename) or 'infopack.zip'
    join_dir = join_dir_for_identity(current_app.config, identity)
    os.makedirs(join_dir, exist_ok=True)
    dest = os.path.join(join_dir, stored_name)
    f.save(dest)

    cfg.infopack_filename = stored_name
    cfg.infopack_original_filename = original_name
    cfg.infopack_uploaded_at = datetime.datetime.utcnow()
    cfg.infopack_size = os.path.getsize(dest)

    picked = auto_pick_rules_member(dest)
    if picked:
        cfg.rules_member_name = picked
        cfg.rules_text = extract_member_text(dest, picked)
        cfg.rules_text_extracted_at = datetime.datetime.utcnow()
        flash(f'Infopack uploaded. Auto-picked "{picked}" as the rules text '
              f'— override below if that\'s wrong.', 'success')
    else:
        cfg.rules_member_name = None
        cfg.rules_text = None
        flash('Infopack uploaded, but it has no .txt files inside — '
              'pick a rules file manually is not possible without one.', 'warning')
    db.session.commit()
    return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))


@hub_admin_bp.route('/join/rules-file', methods=['POST'])
@login_required
@_admin_required
def join_pick_rules_file():
    import datetime
    from ..echomail.network_join import extract_member_text, join_dir_for_identity
    identity = _resolve_admin_identity(request.form.get('hub_identity_id'))
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    member = (request.form.get('member_name') or '').strip()
    if not cfg.infopack_filename or not member:
        flash('No infopack uploaded yet.', 'warning')
        return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))

    zip_path = os.path.join(join_dir_for_identity(current_app.config, identity), cfg.infopack_filename)
    text = extract_member_text(zip_path, member)
    if text is None:
        flash(f'Could not extract "{member}" from the infopack.', 'danger')
        return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))

    cfg.rules_member_name = member
    cfg.rules_text = text
    cfg.rules_text_extracted_at = datetime.datetime.utcnow()
    db.session.commit()
    flash(f'Rules text now sourced from "{member}".', 'success')
    return redirect(url_for('hub_admin.index', gen_tab='join', join_identity=identity.id))


@hub_admin_bp.route('/join/requests')
@login_required
@_admin_required
def join_requests():
    identity_filter = request.args.get('identity', type=int)
    pending_q = NetworkJoinRequest.query.filter_by(status='pending')
    reviewed_q = NetworkJoinRequest.query.filter(NetworkJoinRequest.status != 'pending')
    if identity_filter:
        pending_q = pending_q.filter_by(hub_identity_id=identity_filter)
        reviewed_q = reviewed_q.filter_by(hub_identity_id=identity_filter)
    # Real gap found in a full echomail-subsystem audit: unlike `reviewed`
    # below, `pending` had no cap at all -- fed by the public, unauthenticated
    # /join/ form, so a spam/scan burst could grow this list unbounded and
    # slow the page down. Capped generously (well above any realistic
    # legitimate backlog) rather than the tight 50 used for `reviewed`,
    # since every pending item still needs a sysop's actual decision --
    # silently hiding one would be worse than the slow-page problem this
    # fixes. Flash a warning if the cap is ever actually hit.
    pending_count = pending_q.count()
    if pending_count > 500:
        flash(f'{pending_count} pending network join requests -- showing '
              f'the oldest 500. Review/deny some before more can be seen.',
              'warning')
    pending  = pending_q.order_by(NetworkJoinRequest.created_at.asc()).limit(500).all()
    reviewed = reviewed_q.order_by(NetworkJoinRequest.reviewed_at.desc()).limit(50).all()
    identities = HubIdentity.query.order_by(HubIdentity.name).all()
    return render_template('echomail/admin/hub/join_requests.html',
                           pending=pending, reviewed=reviewed,
                           identities=identities, identity_filter=identity_filter)


@hub_admin_bp.route('/join/requests/<int:req_id>')
@login_required
@_admin_required
def join_request_detail(req_id):
    """Full detail view of a single application -- every submitted
    field, generated credentials once approved, and Approve/Deny
    actions available directly from this page."""
    req = NetworkJoinRequest.query.get_or_404(req_id)
    return render_template('echomail/admin/hub/join_request_detail.html', req=req)


@hub_admin_bp.route('/join/requests/<int:req_id>/archive', methods=['POST'])
@login_required
@_admin_required
def archive_join_request(req_id):
    """Snapshot the full application to a JSON file under
    DATA_DIR/network_join_archive/ -- a deliberate, sysop-triggered
    action, not automatic. That directory has no web route pointing at
    it (unlike NETWORK_JOIN_DIR's infopack, which is served through
    network_join.download_infopack), so it's unreachable from outside
    -- see _join_archive_dir()."""
    import json
    import datetime
    from werkzeug.utils import secure_filename

    req = NetworkJoinRequest.query.get_or_404(req_id)

    def _iso(dt):
        return dt.isoformat() if dt else None

    payload = {
        'id': req.id,
        'status': req.status,
        'applicant': {
            'name': req.name,
            'location': req.location,
            'email': req.email,
            'bbs_name': req.bbs_name,
            'bbs_software': req.bbs_software,
            'bbs_os': req.bbs_os,
            'telnet_address': req.telnet_address,
            'website_url': req.website_url,
        },
        'binkp': {
            'ftn_address_requested': req.binkp_ftn_address,
            'crash_or_hold': req.binkp_crash_or_hold,
            'assigned_node_id': req.binkp_node_id,
            'generated_password': req.generated_binkp_password,
        },
        'qwk': {
            'packet_id': req.qwk_packet_id,
            'assigned_node_id': req.qwk_node_id,
            'generated_password': req.generated_qwk_password,
        },
        'notes': req.notes,
        'rules_ack': req.rules_ack,
        'submission_meta': {
            'ip_address': req.ip_address,
            'user_agent': req.user_agent,
            'created_at': _iso(req.created_at),
        },
        'review': {
            'reviewed_at': _iso(req.reviewed_at),
            'reviewed_by': req.reviewed_by,
            'deny_reason': req.deny_reason,
        },
        'archived_at': _iso(datetime.datetime.utcnow()),
        'archived_by': current_user.username,
    }

    archive_dir = _join_archive_dir()
    os.makedirs(archive_dir, exist_ok=True)
    stamp = datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S')
    safe_name = secure_filename(req.bbs_name) or 'application'
    filename = f'{req.id:05d}_{safe_name}_{stamp}.json'
    dest = os.path.join(archive_dir, filename)
    with open(dest, 'w', encoding='utf-8') as f:
        json.dump(payload, f, indent=2)

    flash(f'Application archived to {filename}.', 'success')
    return redirect(url_for('hub_admin.join_request_detail', req_id=req.id))


_send_join_approval_email = hub_ops.send_join_approval_email


@hub_admin_bp.route('/join/requests/<int:req_id>/resend-email', methods=['POST'])
@login_required
@_admin_required
def resend_join_request_email(req_id):
    """Manually re-send the credentials email for an already-approved
    request. See _send_join_approval_email()'s own docstring for why
    this re-sends rather than regenerates."""
    req = NetworkJoinRequest.query.get_or_404(req_id)
    if req.status != 'approved':
        flash('Can only resend credentials for an approved request.', 'warning')
        return redirect(url_for('hub_admin.join_requests'))
    ok, msg = _send_join_approval_email(req)
    flash(msg, 'success' if ok else 'warning')
    return redirect(url_for('hub_admin.join_requests'))


@hub_admin_bp.route('/join/requests/<int:req_id>/approve', methods=['POST'])
@login_required
@_admin_required
def approve_join_request(req_id):
    """Approve a pending network join request. Creates a BinkPNode
    and/or a QWKNode depending on which transport section(s) the
    applicant filled in -- driven entirely by the data, not an admin
    choice in the UI. Passwords are always hub-generated (never
    applicant-supplied), mirroring approve_qwk_request()'s rule."""
    req = NetworkJoinRequest.query.get_or_404(req_id)
    try:
        ok, msg = hub_ops.approve_join_request(req, current_user.username)
    except hub_ops.HubOpError as exc:
        db.session.rollback()
        flash(str(exc), 'warning' if req.status != 'pending' else 'danger')
        return redirect(url_for('hub_admin.join_requests'))
    # The credentials email is best effort and never blocks the approval.
    flash(f'Approved! {msg}' if ok else f'Approved, but {msg}',
         'success' if ok else 'warning')
    return redirect(url_for('hub_admin.join_requests'))


@hub_admin_bp.route('/join/requests/<int:req_id>/deny', methods=['POST'])
@login_required
@_admin_required
def deny_join_request(req_id):
    """Deny a pending network join request with an optional reason."""
    req = NetworkJoinRequest.query.get_or_404(req_id)
    try:
        hub_ops.deny_join_request(req, request.form.get('reason'), current_user.username)
    except hub_ops.HubOpError as exc:
        flash(str(exc), 'warning')
        return redirect(url_for('hub_admin.join_requests'))
    flash(f'Request from {req.bbs_name} denied.', 'info')
    return redirect(url_for('hub_admin.join_requests'))


# ---------------------------------------------------------------------------
# Public nodelist endpoint — no login required; BBS software fetches this
# ---------------------------------------------------------------------------

def _resolve_public_identity(slug):
    """Same resolution rule as anetbbs/web/network_join.py's
    _resolve_identity (kept as a small local duplicate rather than a
    cross-blueprint import): None -> the default identity, a slug ->
    that specific active identity, or None (caller 404s) otherwise."""
    if slug is None:
        return HubIdentity.query.filter_by(is_default=True).first()
    return HubIdentity.query.filter_by(slug=slug, is_active=True).first()


@hub_admin_bp.route('/nodelist', defaults={'slug': None})
@hub_admin_bp.route('/nodelist/<slug>')
def nodelist(slug):
    """Serve a hub identity's NODELIST as a plain-text download. No
    slug -> the install's default identity (the common case, matching
    this route's original single-hub behavior byte-for-byte when the
    default identity still has its seeded zone/net/hub_node/name)."""
    import datetime
    from flask import current_app, Response, abort
    from ..echomail.nodelist import generate_nodelist

    identity = _resolve_public_identity(slug)
    if identity is None:
        abort(404)

    cfg = current_app.config
    sysop = identity.nodelist_sysop or cfg.get('SYSOP_NAME') or 'SysOp'
    location = identity.nodelist_location or cfg.get('BBS_LOCATION') or 'Internet'
    phone = identity.nodelist_phone or '-Unpublished-'
    speed = identity.nodelist_speed or 115200

    today = datetime.date.today()
    day_of_year = today.timetuple().tm_yday
    filename = f'NODELIST.{day_of_year:03d}'

    content = generate_nodelist(
        zone=identity.binkp_zone or 1200,
        net=identity.binkp_net or 1,
        hub_node=identity.binkp_hub_node or 1,
        hub_name=identity.name,
        hub_location=location,
        hub_sysop=sysop,
        hub_phone=phone,
        hub_speed=speed,
        hub_identity_id=identity.id,
    )
    return Response(
        content,
        mimetype='text/plain',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )
