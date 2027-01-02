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
    @limit(N, window=DAY_SECONDS)     optional window (default one hour); two decorators with
                                      different windows on one route keep separate counters
    check(name, n, window)            the same counter for a route that limits only SOME requests
                                      (call it from the view): a 429 response, or None = go on
    check_ai_summary()                the AI summary budget (Quick record: a transcript_only submit,
                                      Process again / Make summary again of a quick record):
                                      AI_SUMMARY_HOURLY per hour AND AI_SUMMARY_DAILY per day per
                                      caller, ONE budget shared by those routes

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
DAY_SECONDS = 86400
UPLOAD = 60        # /consultation/upload-url, /consultation/submit, /documents/upload-url, /documents/submit
FIELDPULSE = 60    # Send/Retry (consultation, vendor list, cart), cart match + link customer
DELETE = 120       # consultation / vendor document / cart delete
INBOUND = 300      # /inbound/cart, per IP (Cloudflare's Email Worker IPs, so generous)
RENAME = 120       # rename a Quick record
# AI cost budget (2026-12-30, Nischal: no one may burn the Claude tokens): every request that
# will cost a plain-summary Claude call, per caller, across the routes that can start one.
AI_SUMMARY_HOURLY = 20
AI_SUMMARY_DAILY = 60
_AI_SUMMARY_BUCKET = "ai_summary"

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


def _key(bucket, caller, index, window_seconds=WINDOW_SECONDS):
    digest = hashlib.sha256(caller.encode("utf-8")).hexdigest()[:24]
    if window_seconds == WINDOW_SECONDS:      # the hourly keys keep their original shape
        return f"{_PREFIX}{bucket}:{digest}:{index}"
    return f"{_PREFIX}{bucket}:w{int(window_seconds)}:{digest}:{index}"


def _window(window_seconds=WINDOW_SECONDS):
    now = _now()
    index = int(now // window_seconds)
    retry_after = max(1, int((index + 1) * window_seconds - now))
    return index, retry_after


def _incr(key, window_seconds=WINDOW_SECONDS):
    pipe = _redis().pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, int(window_seconds) + 60)
    return int(pipe.execute()[0])


def _count(bucket, caller, n, window_seconds):
    """Use up one unit of (bucket, caller, window). Returns retry_after seconds when that
    was over `n`, else None. Fails OPEN (Redis down / slow / skipped -> None)."""
    if _now() < _skip_until:
        return None
    index, retry_after = _window(window_seconds)
    try:
        over = _incr(_key(bucket, caller, index, window_seconds), window_seconds) > n
    except Exception as exc:  # noqa: BLE001 — never fail a request because of the limiter
        _unavailable(exc)
        return None
    return retry_after if over else None


def _too_many(retry_after):
    resp = make_response(jsonify({"error": RATE_LIMITED, "retry_after": retry_after}), 429)
    resp.headers["Retry-After"] = str(retry_after)
    return resp


def limit(per_window, by="user", window=WINDOW_SECONDS):
    """Route decorator. by="user": Clerk user id, else IP; by="ip": always the IP.
    `window` = seconds (default one hour). Every request that reaches it uses up one unit
    (over the limit -> 429)."""
    def deco(view):
        bucket = view.__name__

        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            caller = _caller() if by == "user" else "ip:" + (request.remote_addr or "unknown")
            retry_after = _count(bucket, caller, per_window, window)
            if retry_after is not None:
                return _too_many(retry_after)
            return view(*args, **kwargs)
        wrapper.rate_limit = per_window
        return wrapper
    return deco


def check(name, per_window, window=WINDOW_SECONDS):
    """For a route that limits only SOME of its requests: call it from the view when the
    request will cost something. Uses up one unit of (name, caller, window); returns the
    429 response when over, else None. Same caller key, hashing and fail-open rules as
    @limit; `name` gets its own counters (never shared with a route decorator's)."""
    retry_after = _count("chk:" + name, _caller(), per_window, window)
    return None if retry_after is None else _too_many(retry_after)


def check_ai_summary():
    """The AI summary budget: AI_SUMMARY_HOURLY per hour, then AI_SUMMARY_DAILY per day.
    An hourly refusal stops there (the daily counter is not touched); a request the daily
    budget refuses has used one hourly unit. Returns a 429 response or None."""
    return (check(_AI_SUMMARY_BUCKET, AI_SUMMARY_HOURLY, WINDOW_SECONDS)
            or check(_AI_SUMMARY_BUCKET, AI_SUMMARY_DAILY, DAY_SECONDS))
