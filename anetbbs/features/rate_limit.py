"""
Tiny in-memory sliding-window rate limiter.

Single-process only — fine for a typical BBS. Not safe across multiple
gunicorn workers without an external store; flag in deployment docs.

Usage:
    from anetbbs.features.rate_limit import rate_limit

    @app.route('/login', methods=['POST'])
    @rate_limit('login', limit=10, window=300)   # 10 / 5 min
    def login():
        ...

By default the key is the client IP. Pass `key_fn=lambda: current_user.id`
for per-user limits.
"""
import random
import time
import threading
from collections import defaultdict, deque
from functools import wraps
from flask import request, jsonify, abort

_buckets = defaultdict(deque)
_lock = threading.Lock()

# Real gap found in a security audit (ironic, in the rate limiter
# itself): _gc() only prunes stale TIMESTAMPS out of the one bucket
# being checked right now -- it never removes the now-empty deque
# (or the dict KEY) from _buckets itself. Every distinct key ever
# seen (by default the client IP; some routes key by user id) got a
# PERMANENT entry for the life of the process, since nothing ever
# revisits a one-time visitor's key again to notice its bucket has
# gone fully stale. On a long-running production server hit by
# scanning bots / dynamic IPs / many distinct users, _buckets only
# grew -- the same "leaky per-key module-level cache" shape as this
# project's own v1.0.21 production incident.
#
# No configured rate-limit window in this app is anywhere near this
# long, so any bucket whose newest timestamp is older than this is
# unambiguously abandoned, regardless of which specific (shorter)
# window its own limiter actually uses -- safe to drop the whole key.
_SWEEP_STALE_SECONDS = 3600
# 1-in-N chance per _check() call of running the sweep -- cheap
# enough (a single dict-comprehension pass) not to need a separate
# timer/thread, matching the same probabilistic-purge pattern already
# used in web/auth.py's _auto_ban_ip().
_SWEEP_PROBABILITY = 500


def _gc(name_key, window):
    """Drop timestamps older than `window` seconds."""
    cutoff = time.time() - window
    bucket = _buckets[name_key]
    while bucket and bucket[0] < cutoff:
        bucket.popleft()


def _sweep_stale_buckets():
    cutoff = time.time() - _SWEEP_STALE_SECONDS
    stale_keys = [k for k, v in _buckets.items() if not v or v[-1] < cutoff]
    for k in stale_keys:
        del _buckets[k]


def _check(name_key, limit, window):
    with _lock:
        _gc(name_key, window)
        if len(_buckets[name_key]) >= limit:
            return False
        _buckets[name_key].append(time.time())
        if random.randint(1, _SWEEP_PROBABILITY) == 1:
            _sweep_stale_buckets()
        return True


def _refund(name_key):
    """Take back the most recent charge on a bucket.

    Login limits call this after a successful login, so only failed
    attempts count toward the auto-ban. Charging every attempt banned
    people who share one address (a household, a club) just for logging
    in normally. Earlier failures stay counted: Synchronet clears an
    address's whole record on success, but then one valid account would
    let an attacker reset the counter between guesses at other accounts.
    """
    with _lock:
        bucket = _buckets.get(name_key)
        if bucket:
            bucket.pop()


_SHARED_KEEP_SECONDS = 3600


def _with_db(fn):
    """Run fn(session) with its own database session (never the
    caller's, so its pending changes aren't committed here)."""
    from flask import has_app_context
    from sqlalchemy.orm import Session
    from ..models import db

    def run():
        with Session(db.engine) as s:
            return fn(s)
    if has_app_context():
        return run()
    from .bbs_ui import _app
    with _app().app_context():
        return run()


def shared_check(name_key, limit, window):
    """_check() counted in the database, so every process shares one
    count (terminal callers can be spread over several worker
    processes). True if allowed (and counted). Falls back to this
    process's own count if the database can't be used."""
    from datetime import datetime, timedelta
    from ..models import RateLimitHit

    def check(s):
        now = datetime.utcnow()
        used = (s.query(RateLimitHit.id)
                .filter(RateLimitHit.key == name_key,
                        RateLimitHit.at >= now - timedelta(seconds=window))
                .count())
        if used >= limit:
            return False
        s.add(RateLimitHit(key=name_key, at=now))
        if random.randint(1, _SWEEP_PROBABILITY) == 1:
            s.query(RateLimitHit).filter(
                RateLimitHit.at < now - timedelta(seconds=_SHARED_KEEP_SECONDS)
            ).delete(synchronize_session=False)
        s.commit()
        return True
    try:
        return _with_db(check)
    except Exception:
        return _check(name_key, limit, window)


def shared_refund(name_key):
    """_refund() for shared_check(): take back the newest attempt."""
    from ..models import RateLimitHit

    def refund(s):
        newest = (s.query(RateLimitHit.id).filter(RateLimitHit.key == name_key)
                  .order_by(RateLimitHit.id.desc()).first())
        if newest is not None:
            s.query(RateLimitHit).filter(RateLimitHit.id == newest.id).delete(
                synchronize_session=False)
            s.commit()
    try:
        _with_db(refund)
    except Exception:
        _refund(name_key)


def rate_limit(name, limit, window, key_fn=None, on_block=None, on_exceed=None):
    """Decorator. `name` is a unique identifier for the route. `limit`
    is the maximum allowed requests in `window` seconds. Either can also
    be a zero-arg callable, resolved fresh on every request instead of
    once at decoration time — use this when the threshold needs to come
    from a sysop-editable setting (e.g. AutoBanConfig) rather than being
    a fixed constant. `key_fn` is a callable returning a string identifier
    (default: client IP). `on_block` is a callable returning a Flask
    response when blocked (default: 429 JSON for /api/* paths, plain
    abort(429) otherwise). `on_exceed` is an optional no-arg side-effect
    callable fired before the 429 response (e.g. to trigger an auto-ban);
    exceptions are swallowed.
    """
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if key_fn is None:
                key = request.remote_addr or 'unknown'
            else:
                key = str(key_fn())
            bucket_key = f'{name}:{key}'
            resolved_limit = limit() if callable(limit) else limit
            resolved_window = window() if callable(window) else window
            if not _check(bucket_key, resolved_limit, resolved_window):
                if on_exceed is not None:
                    try:
                        on_exceed()
                    except Exception:
                        pass
                if on_block is not None:
                    return on_block()
                if request.path.startswith('/api/'):
                    return jsonify({
                        'error': 'rate limited',
                        'limit': resolved_limit,
                        'window_seconds': resolved_window,
                    }), 429
                abort(429, description=f'Too many requests — limit '
                      f'{resolved_limit} per {resolved_window // 60 or 1} min(s).')
            return fn(*args, **kwargs)
        return wrapper
    return deco


def _user_or_ip():
    """Default key for authenticated rate limits — user.id if logged in,
    else IP. Used for /imsg/send-style routes."""
    from flask_login import current_user
    if current_user.is_authenticated:
        return f'u{current_user.id}'
    return request.remote_addr or 'unknown'
