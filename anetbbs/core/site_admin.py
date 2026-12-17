"""Site administration shared by the web admin and the command-line tools
(anetbbs-cfg's Site section, anetbbs-admin): themes, webhooks, RSS feeds,
the social-posting queue, the BBS directory (peers), the federation
registry, dial-out destinations and the connection test.

Needs a Flask app context. Refused requests raise SiteAdminError with a
message for the sysop.
"""
import datetime
import json
import os
import socket
from urllib.parse import urlparse

from ..models import (db, Theme, User, Webhook, RssFeed, SocialPost, PeerBbs,
                      RegistryEntry, DialoutDestination)


class SiteAdminError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


def _text(data, key, limit=None, required=None):
    v = (data.get(key) or "").strip()
    if required and not v:
        raise SiteAdminError(required)
    if limit and len(v) > limit:
        raise SiteAdminError(f"{key.replace('_', ' ').capitalize()}: at most {limit} characters.")
    return v


# ---------------------------------------------------------------- themes

def save_theme(theme, data):
    """Create (theme=None) or update a theme. css_variables must be JSON;
    marking one default clears the flag on the others."""
    name = _text(data, "name", 50, "Name and display name are required.")
    display = _text(data, "display_name", 100, "Name and display name are required.")
    css = (data.get("css_variables") or "").strip()
    try:
        json.loads(css)
    except ValueError:
        raise SiteAdminError("CSS Variables must be valid JSON.") from None
    other = Theme.query.filter_by(name=name).first()
    if other is not None and other is not theme:
        raise SiteAdminError(f'A theme named "{name}" already exists.')
    if data.get("is_default") and not (theme is not None and theme.is_default):
        Theme.query.update({"is_default": False}, synchronize_session="fetch")
    if theme is None:
        theme = Theme(css_variables=css)
        db.session.add(theme)
    theme.name, theme.display_name, theme.css_variables = name, display, css
    theme.description = (data.get("description") or "").strip() or None
    theme.is_default = bool(data.get("is_default"))
    theme.is_active = bool(data.get("is_active", True))
    db.session.commit()
    return theme


def delete_theme(theme):
    """Refuses the default theme; users on it fall back to the default."""
    if theme.is_default:
        raise SiteAdminError("Cannot delete the default theme. Set another theme as default first.")
    User.query.filter_by(theme_id=theme.id).update({"theme_id": None}, synchronize_session="fetch")
    db.session.delete(theme)
    db.session.commit()


# ---------------------------------------------------------------- webhooks

WEBHOOK_EVENTS = ["shout", "post", "bulletin", "login", "achievement", "broadcast",
                  "sysop_page", "echomail"]


def save_webhook(hook, data):
    """Create (hook=None) or update a webhook (always POSTed, as from the
    web form). A board only applies to the 'post' event; the sender
    refuses anything but http(s), so that is checked here up front."""
    name = _text(data, "name", 120, "Name + URL required.")
    url = _text(data, "url", 500, "Name + URL required.")
    if urlparse(url).scheme not in ("http", "https"):
        raise SiteAdminError("The URL must start with http:// or https://.")
    event = (data.get("event") or "shout").strip()
    if event not in WEBHOOK_EVENTS:
        raise SiteAdminError(f"Unknown event {event!r}.")
    if hook is None:
        hook = Webhook()
        db.session.add(hook)
    hook.name, hook.url, hook.event, hook.method = name, url, event, "POST"
    hook.template = (data.get("template") or "").strip() or None
    hook.secret = (data.get("secret") or "").strip() or None
    hook.is_active = bool(data.get("is_active", True))
    hook.board_id = (data.get("board_id") or None) if event == "post" else None
    db.session.commit()
    return hook


# ---------------------------------------------------------------- RSS

def check_feed_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SiteAdminError("Feed URL must start with http:// or https:// "
                             "(got no scheme, or an unsupported one like webcal://).")
    if not parsed.hostname:
        raise SiteAdminError("Feed URL has no host.")


def save_feed(feed, data):
    """Create (feed=None) or update an RSS feed; the URL is checked the
    same way the background fetcher checks it."""
    name = _text(data, "name", 120, "Name and URL are required.")
    url = _text(data, "url", 500, "Name and URL are required.")
    check_feed_url(url)
    if feed is None:
        if RssFeed.query.filter_by(url=url).first():
            raise SiteAdminError("A feed with that URL already exists.")
        feed = RssFeed(url=url)
        db.session.add(feed)
    feed.name, feed.url = name, url
    feed.site_url = _text(data, "site_url", 500) or None
    feed.description = _text(data, "description", 500) or None
    feed.category = _text(data, "category", 60) or "general"
    feed.sort_order = int(data.get("sort_order") or 0)
    feed.is_active = bool(data.get("is_active", True))
    feed.min_access_level = int(data.get("min_access_level") or 0)
    db.session.commit()
    return feed


def refresh_feed(feed):
    """Fetch now; returns the number of new items."""
    from ..rss.poller import fetch_one_now
    return fetch_one_now(feed.id)


# ---------------------------------------------------------------- social posting

def social_platforms(config):
    return {
        "bluesky": bool(config.get("BLUESKY_HANDLE") and config.get("BLUESKY_APP_PASSWORD")),
        "mastodon": bool(config.get("MASTODON_INSTANCE_URL") and config.get("MASTODON_ACCESS_TOKEN")),
    }


MANUAL_POST_IMAGE_MAX_SIZE = 5 * 1024 * 1024


def image_to_png(raw):
    """Any readable image as PNG bytes."""
    if len(raw) > MANUAL_POST_IMAGE_MAX_SIZE:
        raise SiteAdminError(f"Image too large. Maximum size is "
                             f"{MANUAL_POST_IMAGE_MAX_SIZE // (1024 * 1024)}MB.")
    from io import BytesIO
    from PIL import Image
    try:
        img = Image.open(BytesIO(raw))
        img.verify()
        img = Image.open(BytesIO(raw)).convert("RGB")
    except Exception:
        raise SiteAdminError("That file is not a readable image.") from None
    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def queue_social_post(text, png_bytes=None):
    text = (text or "").strip()
    if not text:
        raise SiteAdminError("Post text cannot be empty.")
    from ..features.social_queue import queue_manual_post
    post = queue_manual_post(text, png_bytes, label="Manual post")
    if post is None:
        raise SiteAdminError("Failed to queue post — please try again.")
    return post


def _remove_post_image(post):
    if post.image_path:
        try:
            os.remove(post.image_path)
        except OSError:
            pass


def set_social_text(post, text):
    if post.status != "pending":
        raise SiteAdminError("Only a pending post can be changed.")
    text = (text or "").strip()
    if not text:
        raise SiteAdminError("Post text cannot be empty.")
    post.text = text
    db.session.commit()


def skip_social_post(post):
    if post.status == "pending":
        post.status = "skipped"
        db.session.commit()
        _remove_post_image(post)


def publish_social_post(post, config):
    """Post to every platform with credentials set, now. Returns
    (any_success, {platform: link or 'error: ...'})."""
    if post.status != "pending":
        raise SiteAdminError("Only a pending post can be published.")
    configured = social_platforms(config)
    if not any(configured.values()):
        raise SiteAdminError("No platform is configured — set Bluesky and/or Mastodon "
                             "credentials first.")
    image = None
    if post.image_path and os.path.isfile(post.image_path):
        with open(post.image_path, "rb") as f:
            image = f.read()
    results, any_ok = {}, False
    if configured["bluesky"]:
        from ..features import social_bluesky
        ok, detail = social_bluesky.post(config["BLUESKY_HANDLE"], config["BLUESKY_APP_PASSWORD"],
                                         post.text, image, post.trigger_label or "")
        results["bluesky"] = detail if ok else f"error: {detail}"
        any_ok = any_ok or ok
    if configured["mastodon"]:
        from ..features import social_mastodon
        ok, detail = social_mastodon.post(config["MASTODON_INSTANCE_URL"],
                                          config["MASTODON_ACCESS_TOKEN"],
                                          post.text, image, post.trigger_label or "")
        results["mastodon"] = detail if ok else f"error: {detail}"
        any_ok = any_ok or ok
    post.result_json = json.dumps(results)
    post.status = "posted" if any_ok else "failed"
    post.posted_at = datetime.datetime.utcnow()
    db.session.commit()
    _remove_post_image(post)
    return any_ok, results


def social_queue():
    pending = SocialPost.query.filter_by(status="pending").order_by(SocialPost.created_at.desc()).all()
    history = (SocialPost.query.filter(SocialPost.status != "pending")
               .order_by(SocialPost.created_at.desc()).limit(30).all())
    return pending + history


# ---------------------------------------------------------------- BBS directory (peers)

def save_peer(peer, data):
    """Edit a directory entry (the web form's limits), or add one, which
    the sysop adds already approved."""
    name = _text(data, "name", 120)
    host = _text(data, "hostname", 160)
    if peer is None:
        if not name or not host:
            raise SiteAdminError("Name and hostname are required.")
        peer = PeerBbs(name=name, hostname=host, is_approved=True)
        db.session.add(peer)
    if name:
        peer.name = name
    if host:
        peer.hostname = host
    try:
        peer.telnet_port = int(data.get("telnet_port") or 23)
    except (TypeError, ValueError):
        pass
    peer.web_url = _text(data, "web_url", 400) or None
    peer.location = _text(data, "location", 120) or None
    peer.software = _text(data, "software", 80) or None
    peer.ftn_address = _text(data, "ftn_address", 60) or None
    peer.description = (data.get("description") or "").strip() or None
    peer.is_active = bool(data.get("is_active", True))
    db.session.commit()
    return peer


# ---------------------------------------------------------------- federation registry (hub only)

def registry_entries():
    return (RegistryEntry.query.order_by(RegistryEntry.is_listed.desc(),
                                         RegistryEntry.is_approved.desc(),
                                         RegistryEntry.registered_at.desc()).all())


def approve_registry_entry(e):
    if not e.is_verified:
        raise SiteAdminError(f"{e.host}: cannot approve — registrant has not "
                             f"verified their contact email yet.")
    e.is_approved = e.is_listed = True
    db.session.commit()


def reject_registry_entry(e):
    """Delist; the row stays until deleted."""
    e.is_approved = e.is_listed = False
    db.session.commit()


def edit_registry_entry(e, data):
    """Only the descriptive fields; host, contact email and verification
    change only by deleting and re-registering."""
    try:
        msp = int(data.get("msp_port", e.msp_port))
        systat = int(data.get("systat_port", e.systat_port))
    except (TypeError, ValueError):
        raise SiteAdminError("Ports must be integers.") from None
    e.name = (data.get("name") or e.name).strip()
    e.sysop = (data.get("sysop") or "").strip()
    e.location = (data.get("location") or "").strip()
    e.software = (data.get("software") or "ANetBBS").strip()
    e.software_version = (data.get("software_version") or "").strip()
    e.notes = (data.get("notes") or "").strip()
    e.msp_port, e.systat_port = msp, systat
    db.session.commit()


def probe_registry_entry(e):
    """Probe a registered BBS's systat port now; returns (ok, ms, detail)."""
    from ..web.peer_health import _systat_probe
    ok, ms, detail = _systat_probe(e.host, e.systat_port or 11)
    e.last_probe_at = datetime.datetime.utcnow()
    e.last_probe_ok = ok
    e.consecutive_probe_failures = 0 if ok else (e.consecutive_probe_failures or 0) + 1
    db.session.commit()
    return ok, ms, detail


def self_register_now(app):
    """Register or heartbeat this BBS with the upstream hub now. Returns
    (ok, message)."""
    from ..msp.registry_client import _tick
    try:
        result = _tick(app)
    except Exception as exc:
        return False, f"Self-registration failed: {exc}"
    if result.get("ok"):
        return True, "Self-registration sent; the hub's answer is in the status."
    return False, f"Self-registration did not go through: {result.get('reason', 'unknown error')}"


def self_registration_status(app):
    from ..msp.registry_client import _load_state
    return _load_state(app)


# ---------------------------------------------------------------- dial-out

DIALOUT_PROTOCOLS = ["telnet", "rlogin", "ssh"]


def save_dialout(dest, data):
    name = _text(data, "name", 120, "Name + hostname required.")
    host = _text(data, "hostname", 160, "Name + hostname required.")
    protocol = (data.get("protocol") or "telnet").strip()
    if protocol not in DIALOUT_PROTOCOLS:
        raise SiteAdminError(f"Unknown protocol {protocol!r}.")
    port = int(data.get("port") or 23)
    if not 1 <= port <= 65535:
        raise SiteAdminError("Port must be 1 to 65535.")
    if dest is None:
        dest = DialoutDestination()
        db.session.add(dest)
    dest.name, dest.hostname, dest.port, dest.protocol = name, host, port, protocol
    dest.description = (data.get("description") or "").strip() or None
    dest.sort_order = int(data.get("sort_order") or 100)
    dest.is_active = bool(data.get("is_active", True))
    db.session.commit()
    return dest


# ---------------------------------------------------------------- connection test

DEFAULT_PROBES = [
    ("Web HTTP", 80, "GET / HTTP/1.0\r\nHost: {host}\r\n\r\n"),
    ("Web HTTPS", 443, None),
    ("Telnet", 2233, None),
    ("Telnet", 23, None),
    ("SSH", 2234, None),
    ("SSH", 22, None),
    ("Rlogin", 513, None),
    ("Finger", 79, "\r\n"),
    ("IRC", 6667, None),
    ("BinkP", 24554, None),
]


def parse_probe_ports(spec):
    """"Telnet:2233,IRC:6667" or "23,22" -> [(label, port, None)]; bad
    entries are skipped. Blank means the default list."""
    spec = (spec or "").strip()
    if not spec:
        return list(DEFAULT_PROBES)
    probes = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        label, _, port = part.rpartition(":") if ":" in part else ("TCP", "", part)
        try:
            probes.append((label.strip() or "TCP", int(port.strip()), None))
        except ValueError:
            continue
    return probes


def connection_test(host, probes, timeout=5):
    """TCP-connect each port, reading a short banner. Returns a list of
    {'label', 'port', 'ok', 'ms', 'note'}."""
    results = []
    for label, port, banner in probes:
        entry = {"label": label, "port": port, "ok": False, "ms": None, "note": ""}
        try:
            t0 = datetime.datetime.utcnow()
            sock = socket.create_connection((host, port), timeout=timeout)
            entry["ms"] = int((datetime.datetime.utcnow() - t0).total_seconds() * 1000)
            if banner:
                try:
                    sock.sendall(banner.format(host=host).encode())
                except OSError:
                    pass
            try:
                sock.settimeout(2)
                data = sock.recv(256)
                if data:
                    entry["note"] = (data[:120].decode("utf-8", errors="replace")
                                     .replace("\r", "\\r").replace("\n", "\\n"))
            except OSError:
                pass
            sock.close()
            entry["ok"] = True
        except OSError as exc:
            entry["note"] = str(exc)
        results.append(entry)
    return results
