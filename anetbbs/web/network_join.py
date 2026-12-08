# anetbbs/web/network_join.py
"""
Public "apply to join this network" page.

GET/POST /join/               -- the application form (default hub identity)
GET      /join/infopack.zip   -- download the sysop-uploaded infopack
GET/POST /join/<slug>/               -- same, for a non-default HubIdentity
GET      /join/<slug>/infopack.zip   -- ditto

Only exists on the designated hub install (REGISTRY_MODE_ENABLED) AND
only once the sysop has enabled + configured it via Hub Management's
"Join Form" tab (anetbbs/web/hub_admin.py) -- same _require_hub_mode()
gating convention as anetbbs/web/qwk_hub.py and anetbbs/web/registry.py.

Most installs only ever have one HubIdentity, so /join/ (no slug) is
all they'll ever use -- see models.HubIdentity. The slugged routes
exist for a sysop running more than one real hub network to give each
its own application form/URL.

This is a real browser form (not a machine/API client like qwk_hub.py
or registry.py), so it uses normal Flask-WTF CSRF tokens rather than
being csrf-exempted -- anonymous Flask sessions still get a session
cookie for CSRF token storage fine.
"""
import logging
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from flask import (Blueprint, render_template,
                   flash, request, abort, current_app, send_from_directory)
from flask_wtf import FlaskForm
from wtforms import (StringField, TextAreaField, BooleanField, SubmitField,
                     HiddenField)
from wtforms.validators import DataRequired, Length, Optional, Email, Regexp

from ..models import db, NetworkJoinConfig, NetworkJoinRequest, HubIdentity
from ..echomail.network_join import join_dir_for_identity

logger = logging.getLogger(__name__)

network_join_bp = Blueprint('network_join', __name__, url_prefix='/join')


def _require_hub_mode():
    if not current_app.config.get('REGISTRY_MODE_ENABLED'):
        abort(404)


def _peer_ip():
    """Used as the key for _ratelimit_check() below and stamped onto
    NetworkJoinRequest.ip_address.

    Real gap found in a full auth-security audit: this trusted a
    client-supplied X-Forwarded-For header unconditionally, with no
    trusted-proxy boundary -- any direct connection could set an
    arbitrary value to dodge the join-application rate limit entirely.
    web_app.py's ProxyFix (opt-in via TRUST_PROXY_HEADERS) is now the
    only place XFF is trusted, rewriting request.remote_addr itself
    when the sysop has confirmed Flask sits behind their own trusted
    proxy -- see web/auth.py's _client_ip() for the full writeup of
    this same fix.
    """
    return request.remote_addr or ''


def _resolve_identity(slug):
    """None -> the install's default hub identity. A slug -> that
    specific *active* identity, or None if it doesn't exist / isn't
    active (callers 404 on None, same as an unconfigured join form)."""
    if slug is None:
        return HubIdentity.query.filter_by(is_default=True).first()
    return HubIdentity.query.filter_by(slug=slug, is_active=True).first()


class JoinApplicationForm(FlaskForm):
    name = StringField('Your Name', validators=[DataRequired(), Length(max=100)])
    location = StringField('Location', validators=[Optional(), Length(max=150)])
    bbs_name = StringField('BBS / System Name', validators=[DataRequired(), Length(max=100)])
    bbs_software = StringField('BBS Software', validators=[Optional(), Length(max=100)])
    bbs_os = StringField('Operating System', validators=[Optional(), Length(max=100)])
    telnet_address = StringField('Telnet Address', validators=[Optional(), Length(max=200)])
    website_url = StringField('Website URL', validators=[Optional(), Length(max=400)])
    email = StringField('Email Address', validators=[DataRequired(), Email(), Length(max=200)])

    binkp_ftn_address = StringField(
        'BinkP Address (leave blank if QWK/offline-mail only)',
        validators=[Optional(), Length(max=60)])
    binkp_crash_or_hold = StringField(
        'Crash or Hold', validators=[Optional(), Length(max=10)])

    qwk_packet_id = StringField(
        'QWK Packet ID (leave blank if BinkP only)',
        # Real gap found in a full FTP-server security audit: unlike
        # QWKNodeForm (hub_admin.py) and the self-service QWK apply API
        # (qwk_hub.py), this public/unauthenticated field had no charset
        # check -- just Length(max=8) -- yet flows into a filesystem
        # path (the FTP server's per-node QWK home dir) once approved.
        # "../../.." is exactly 8 chars. hub_admin.py's approve_join_
        # request() now also re-validates server-side as defense in
        # depth, but reject garbage at submission time too.
        validators=[Optional(), Length(max=8),
                   Regexp(r'^[A-Za-z0-9]+$',
                         message='QWK Packet ID must be letters and digits only.')])

    notes = TextAreaField('Notes', validators=[Optional(), Length(max=2000)])

    rules_ack = BooleanField(
        'I have read and agree to the rules above',
        validators=[DataRequired(message='You must confirm you read the rules.')])

    # Anti-spam, see _spam_verdict(). `homepage` is the honeypot: kept
    # off-screen by the template, so people never fill it, while form
    # bots fill every input they find. `form_ts` is a signed render time.
    homepage = StringField('Leave this field empty', validators=[Optional()])
    form_ts = HiddenField()

    submit = SubmitField('Submit Application')

    def validate(self, extra_validators=None):
        ok = super().validate(extra_validators=extra_validators)
        if not (self.binkp_ftn_address.data or '').strip() and \
           not (self.qwk_packet_id.data or '').strip():
            self.binkp_ftn_address.errors.append(
                'Fill in either a BinkP address or a QWK packet ID (or both).')
            ok = False
        return ok


def _ratelimit_check(source_ip):
    """Coarse rate limit -- mirrors anetbbs/web/registry.py's
    _ratelimit_check(): a floor per IP plus an hourly cap, both keyed
    off NetworkJoinRequest's own created_at/ip_address columns."""
    if not source_ip:
        return None
    now = datetime.utcnow()
    recent = (NetworkJoinRequest.query
             .filter(NetworkJoinRequest.ip_address == source_ip)
             .filter(NetworkJoinRequest.created_at > now - timedelta(seconds=30))
             .first())
    if recent:
        return 'You already submitted an application recently -- please wait a bit.'
    hour_count = (NetworkJoinRequest.query
                 .filter(NetworkJoinRequest.ip_address == source_ip)
                 .filter(NetworkJoinRequest.created_at > now - timedelta(hours=1))
                 .count())
    if hour_count >= 10:
        return 'Too many applications from this IP -- please wait an hour.'
    return None


# Anti-spam. The form had only CSRF + a per-IP rate limit, and bots do
# fetch the page (so CSRF passes) and rotate IPs, so automated junk
# applications kept landing in the review queue. Two invisible checks,
# no third-party CAPTCHA service, no JavaScript, no CSP change:
#   - a honeypot field (`homepage`) that only bots fill in;
#   - a signed render timestamp: a submission faster than
#     JOIN_MIN_FILL_SECONDS, or without a valid timestamp, is refused.
JOIN_MIN_FILL_SECONDS = 5
JOIN_FORM_MAX_AGE = 24 * 3600
_TS_SALT = 'network-join-form-ts'


def _ts_serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=_TS_SALT)


def _new_form_ts():
    return _ts_serializer().dumps(int(time.time()))


def _spam_verdict(form):
    """None if the submission looks human. Otherwise ('silent', reason)
    for a certain bot (show a fake success, store nothing, notify no one)
    or ('retry', message) for something a real person could hit."""
    if not current_app.config.get('JOIN_FORM_SPAM_CHECKS', True):
        return None
    if (form.homepage.data or '').strip():
        return ('silent', 'honeypot field filled')
    token = (form.form_ts.data or '').strip()
    if not token:
        return ('silent', 'missing form timestamp')
    try:
        rendered = _ts_serializer().loads(token, max_age=JOIN_FORM_MAX_AGE)
    except SignatureExpired:
        return ('retry', 'This form was open too long and has expired -- '
                         'please submit it again.')
    except BadSignature:
        return ('silent', 'bad form timestamp signature')
    if not isinstance(rendered, int) or time.time() - rendered < JOIN_MIN_FILL_SECONDS:
        return ('retry', 'That was submitted too quickly -- please check '
                         'your details and submit again.')
    return None


@network_join_bp.route('/', methods=['GET', 'POST'], defaults={'slug': None})
@network_join_bp.route('/<slug>/', methods=['GET', 'POST'])
def apply(slug):
    _require_hub_mode()
    identity = _resolve_identity(slug)
    if identity is None:
        abort(404)
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    if not cfg.enabled:
        abort(404)

    form = JoinApplicationForm()

    def _render_form():
        # Every render gets a fresh timestamp and an empty honeypot.
        form.form_ts.data = _new_form_ts()
        form.homepage.data = ''
        return render_template('network_join/apply.html', cfg=cfg, form=form, identity=identity)

    if form.validate_on_submit():
        verdict = _spam_verdict(form)
        if verdict is not None:
            kind, detail = verdict
            if kind == 'silent':
                logger.info('Network join spam blocked (%s) from %s: bbs_name=%r',
                            detail, _peer_ip(), (form.bbs_name.data or '')[:100])
                fake = SimpleNamespace(name=form.name.data.strip(),
                                       bbs_name=form.bbs_name.data.strip(),
                                       email=form.email.data.strip())
                return render_template('network_join/submitted.html',
                                       cfg=cfg, req=fake, identity=identity)
            logger.info('Network join submission refused (%s) from %s', detail, _peer_ip())
            flash(detail, 'warning')
            return _render_form()

        rl = _ratelimit_check(_peer_ip())
        if rl:
            flash(rl, 'danger')
            return _render_form()

        req = NetworkJoinRequest(
            hub_identity_id=identity.id,
            name=form.name.data.strip(),
            location=(form.location.data or '').strip() or None,
            bbs_name=form.bbs_name.data.strip(),
            bbs_software=(form.bbs_software.data or '').strip() or None,
            bbs_os=(form.bbs_os.data or '').strip() or None,
            telnet_address=(form.telnet_address.data or '').strip() or None,
            website_url=(form.website_url.data or '').strip() or None,
            email=form.email.data.strip(),
            binkp_ftn_address=(form.binkp_ftn_address.data or '').strip() or None,
            binkp_crash_or_hold=(form.binkp_crash_or_hold.data or '').strip() or None,
            qwk_packet_id=((form.qwk_packet_id.data or '').strip().upper() or None),
            notes=(form.notes.data or '').strip() or None,
            rules_ack=bool(form.rules_ack.data),
            ip_address=_peer_ip(),
            user_agent=(request.headers.get('User-Agent') or '')[:255],
        )
        db.session.add(req)
        db.session.commit()

        from ..features.notify import notify_admins
        notify_admins(
            'network_join_app',
            title=f'Network join application: {req.bbs_name}',
            body=f'{req.bbs_name} ({req.name}) applied to join '
                 f'{cfg.network_name or "the network"}. '
                 f'Review under Admin -> Echomail -> Hub -> Join Requests.',
            target_url='/admin/echomail/hub/join/requests')

        return render_template('network_join/submitted.html', cfg=cfg, req=req, identity=identity)

    return _render_form()


@network_join_bp.route('/infopack.zip', defaults={'slug': None})
@network_join_bp.route('/<slug>/infopack.zip')
def download_infopack(slug):
    _require_hub_mode()
    identity = _resolve_identity(slug)
    if identity is None:
        abort(404)
    cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
    if not cfg.enabled or not cfg.infopack_filename:
        abort(404)
    join_dir = join_dir_for_identity(current_app.config, identity)
    return send_from_directory(
        join_dir, cfg.infopack_filename, as_attachment=True,
        download_name=cfg.infopack_original_filename or cfg.infopack_filename)
