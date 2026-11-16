"""Per-user / per-IP rate limits for the writing routes (security chunk B, S3).

One Redis fixed-window counter per (route, caller, hour), on the same Redis the RQ queue
uses (REDIS_URL). No extra dependency, short Redis timeouts, and it FAILS OPEN: if Redis
is down or slow the request is allowed, with at most one warning per minute in the log.
The limiter can never take the app down.

Interface:
    init_app(app)                     trust ONE proxy hop for the client IP (Render) - ProxyFix x_for=1
    @limit(UPLOAD)                    put it directly UNDER the @app.<method>(...) line
    @limit(INBOUND, by="ip")          always the client IP (the inbound webhook; its secret check
                                      runs BEFORE this decorator, F-120)

Caller key: the signed-in Clerk user id (g.clerk_user_id, set by the orchestrator's Clerk
gate, which runs before any view) when there is one, else the client IP. Both are hashed
before they go into a Redis key, and neither is ever logged.

Over the limit -> 429 {"error": "rate_limited", "retry_after": <seconds>} + Retry-After header.
Every route has its OWN counter (two routes with the same limit don't share a budget).
Reads (GET lists/details, /me, /job-status polling) and /health are never decorated.
"""

import functools
import hashlib
import logging
import os
import threading
import time

from flask import g, jsonify, make_response, request
from werkzeug.middleware.proxy_fix import ProxyFix

logger = logging.getLogger("voice_intake.orchestrator.ratelimit")

# --- Limits: requests per caller per route per hour (the only place they live) -----
WINDOW_SECONDS = 3600
UPLOAD = 60        # /consultation/upload-url, /consultation/submit, /documents/upload-url, /documents/submit
FIELDPULSE = 60    # Send/Retry (consultation, vendor list, cart), cart match + link customer
DELETE = 120       # consultation / vendor document / cart delete
INBOUND = 300      # /inbound/cart, per IP (Cloudflare's Email Worker IPs, so generous)

RATE_LIMITED = "rate_limited"

_PREFIX = "rl:v1:"
_REDIS_TIMEOUT = 0.5          # seconds, connect and each command
_SKIP_AFTER_FAILURE = 30      # seconds without trying Redis after a failure (no 0.5 s per request)
_WARN_EVERY = 60              # seconds between "limiter unavailable" warnings

_client = None                # lazy redis.Redis; tests replace it
_client_lock = threading.Lock()
_skip_until = 0.0
_last_warning = 0.0
_now = time.time              # tests replace it


def init_app(app):
    """Render's proxy appends the real client address to X-Forwarded-For; trust exactly one
    hop (the last entry), so a client can't fake its IP by sending its own X-Forwarded-For.
    Only REMOTE_ADDR changes (no proto/host rewriting)."""
    if not isinstance(app.wsgi_app, ProxyFix):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=0, x_host=0, x_port=0,
                                x_prefix=0)
    return app


def _redis():
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                from redis import Redis
                from redis.backoff import NoBackoff
                from redis.retry import Retry
                # Same URL as the queue (queue_setup.REDIS_URL); own client with short
                # timeouts and NO retries (redis-py retries 3x by default).
                _client = Redis.from_url(
                    os.environ.get("REDIS_URL", "redis://localhost:6379"),
                    socket_connect_timeout=_REDIS_TIMEOUT, socket_timeout=_REDIS_TIMEOUT,
                    retry=Retry(NoBackoff(), 0), retry_on_timeout=False)
    return _client


def _unavailable(exc):
    """Fail open: remember not to try Redis for a while, warn at most once a minute."""
    global _skip_until, _last_warning
    now = _now()
    _skip_until = now + _SKIP_AFTER_FAILURE
    if now - _last_warning >= _WARN_EVERY:
        _last_warning = now
        logger.warning("Rate limiter unavailable (%s): requests are allowed without a limit",
                       type(exc).__name__)


def _caller():
    uid = getattr(g, "clerk_user_id", None)
    if isinstance(uid, str) and uid:
        return "u:" + uid
    return "ip:" + (request.remote_addr or "unknown")


def _key(bucket, caller, window):
    digest = hashlib.sha256(caller.encode("utf-8")).hexdigest()[:24]
    return f"{_PREFIX}{bucket}:{digest}:{window}"


def _window():
    now = _now()
    window = int(now // WINDOW_SECONDS)
    retry_after = max(1, int((window + 1) * WINDOW_SECONDS - now))
    return window, retry_after


def _incr(key):
    pipe = _redis().pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, WINDOW_SECONDS + 60)
    return int(pipe.execute()[0])


def _too_many(retry_after):
    resp = make_response(jsonify({"error": RATE_LIMITED, "retry_after": retry_after}), 429)
    resp.headers["Retry-After"] = str(retry_after)
    return resp


def limit(per_hour, by="user"):
    """Route decorator. by="user": Clerk user id, else IP; by="ip": always the IP.
    Every request that reaches it uses up one unit (over the limit -> 429)."""
    def deco(view):
        bucket = view.__name__

        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            if _now() < _skip_until:
                return view(*args, **kwargs)
            caller = _caller() if by == "user" else "ip:" + (request.remote_addr or "unknown")
            window, retry_after = _window()
            key = _key(bucket, caller, window)
            try:
                over = _incr(key) > per_hour
            except Exception as exc:  # noqa: BLE001 — never fail a request because of the limiter
                _unavailable(exc)
                over = False
            if over:
                return _too_many(retry_after)
            return view(*args, **kwargs)
        wrapper.rate_limit = per_hour
        return wrapper
    return deco
