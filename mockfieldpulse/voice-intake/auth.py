"""Who may do what, and which browser origins may call the API (security chunk A).

S1, admin-only actions. `ADMIN_USER_IDS` (orchestrator env) = comma-separated Clerk
user ids (spaces trimmed, empties ignored). The routes that delete our records or
make the worker send to FieldPulse are wrapped in `@admin_only`:
  - signed-in admin          -> the route runs
  - signed-in, not an admin  -> 403 {"error": "admin_only"}
  - ADMIN_USER_IDS unset/empty -> 403 {"error": "admin_not_configured"} for EVERYONE
    (fail closed; one warning at startup)
A request without a Clerk session never gets here: the orchestrator's before_request
gate answers 401 first. The env is read on every check (cheap), so tests and a Render
restart after an env change see the current value. Ids are never logged.

S2, CORS. `CORS_ALLOWED_ORIGINS` = comma-separated exact origins
(`https://app.example.com`, scheme + host [+ port], no path). Set -> Flask-CORS allows
exactly those (an entry that is not a plain origin is ignored with a warning; if none is
left, no browser origin is allowed; that includes a variable that is SET but empty or
only commas/spaces, F-116). Only an ABSENT variable -> "*" as before, with a startup
warning, so a deploy without the env doesn't break the app. Requests without an Origin header
(the Cloudflare Email Worker on /inbound/cart, Render's /health check, curl) are not
affected either way: CORS only adds response headers for browsers.

S9 (2026-12-24) access list: ALLOWED_USER_IDS = comma-separated Clerk user ids that may
use the app at all (the free replacement for Clerk's paid allowlist). Allowed set =
ALLOWED_USER_IDS + ADMIN_USER_IDS (an admin can't lock themselves out). Checked by the
orchestrator's Clerk gate right after the session is verified (refuse_unlisted), so every
protected route is covered: 403 {"error": "not_allowed"}. ABSENT or no valid id = every
signed-in user allowed, as before, with one startup warning. Ids are never logged.

Interface: init_app(app), admin_only(view), current_user_is_admin(), is_admin(user_id),
admin_problem(user_id), is_admin_configured(), cors_origins(), access_problem(user_id),
refuse_unlisted(user_id), is_access_list_configured().
"""

import functools
import logging
import os
import re

from flask import g, jsonify
from flask_cors import CORS

# A child of the orchestrator logger, so the lines use its stdout handler.
logger = logging.getLogger("voice_intake.orchestrator.auth")

ADMIN_ONLY = "admin_only"
ADMIN_NOT_CONFIGURED = "admin_not_configured"
NOT_ALLOWED = "not_allowed"

# Headers/methods the React app needs (Clerk bearer token; Sentry trace propagation:
# sentry-trace + baggage; DELETE for the admin / document / cart deletes).
_ALLOW_HEADERS = ["Content-Type", "Authorization", "sentry-trace", "baggage"]
_METHODS = ["GET", "POST", "DELETE", "OPTIONS"]

# scheme://host[:port], nothing else. No regex characters can pass, so Flask-CORS
# always compares these literally (it treats strings with * ? $ ^ [ ] ( ) \ as regexes).
_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{1,5})?$")


def _csv(name):
    return [p.strip() for p in os.environ.get(name, "").split(",") if p.strip()]


# --- S1: admin ---------------------------------------------------------------------

def admin_problem(user_id):
    """None when `user_id` is an admin, else the fixed error code."""
    ids = frozenset(_csv("ADMIN_USER_IDS"))
    if not ids:
        return ADMIN_NOT_CONFIGURED
    if isinstance(user_id, str) and user_id in ids:
        return None
    return ADMIN_ONLY


def is_admin_configured():
    return bool(_csv("ADMIN_USER_IDS"))


def is_admin(user_id):
    return admin_problem(user_id) is None


def current_user_is_admin():
    """For GET /me: the signed-in user (set by the Clerk gate) is an admin."""
    return is_admin(getattr(g, "clerk_user_id", None))


def admin_only(view):
    """Route decorator: 403 {"error": <code>} unless the signed-in user is an admin.
    Put it UNDER the @app.<method>(...) line."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        problem = admin_problem(getattr(g, "clerk_user_id", None))
        if problem:
            logger.info("Refused admin-only request: %s", problem)
            return jsonify({"error": problem}), 403
        return view(*args, **kwargs)
    return wrapper


# --- S9: access list ---------------------------------------------------------------

def is_access_list_configured():
    return bool(_csv("ALLOWED_USER_IDS"))


def access_problem(user_id):
    """None when `user_id` may use the app, else NOT_ALLOWED. No list = everyone signed in."""
    allowed = frozenset(_csv("ALLOWED_USER_IDS"))
    if not allowed:
        return None
    if isinstance(user_id, str) and (user_id in allowed or is_admin(user_id)):
        return None
    return NOT_ALLOWED


def refuse_unlisted(user_id):
    """For the Clerk gate, after the session is verified: None = go on, else the 403
    response (fixed text in the log, never the id)."""
    problem = access_problem(user_id)
    if problem is None:
        return None
    logger.info("Refused request: signed-in user is not on ALLOWED_USER_IDS")
    return jsonify({"error": problem}), 403


# --- S2: CORS ----------------------------------------------------------------------

def cors_origins():
    """The origins Flask-CORS should allow: "*" only when CORS_ALLOWED_ORIGINS is ABSENT;
    when it is present (even empty / only commas), the list of valid exact origins
    (maybe empty = no browser origin, F-116)."""
    if "CORS_ALLOWED_ORIGINS" not in os.environ:
        return "*"
    raw = _csv("CORS_ALLOWED_ORIGINS")
    origins = []
    for entry in raw:
        o = entry[:-1] if entry.endswith("/") else entry
        if _ORIGIN_RE.match(o):
            if o not in origins:
                origins.append(o)
        else:
            logger.warning("CORS_ALLOWED_ORIGINS: ignored an entry that is not a plain "
                           "origin like https://app.example.com")
    if not origins:
        logger.error("CORS_ALLOWED_ORIGINS is set but has no valid origin: browsers "
                     "can't call the API from any origin")
    return origins


def init_app(app):
    """Configure CORS on the Flask app and log the startup warnings (once per process)."""
    origins = cors_origins()
    if origins == "*":
        logger.warning("CORS_ALLOWED_ORIGINS is not set: the API allows any browser "
                       "origin (*). Set it to the app's origin.")
    else:
        logger.info("CORS: %d allowed origin(s)", len(origins))
    CORS(app, origins=origins, allow_headers=_ALLOW_HEADERS, methods=_METHODS)
    if not is_admin_configured():
        logger.warning("ADMIN_USER_IDS is not set: nobody is an admin, so Delete and "
                       "Send to FieldPulse are refused (403 admin_not_configured)")
    if not is_access_list_configured():
        logger.warning("ALLOWED_USER_IDS is not set: every signed-in Clerk user can use "
                       "the app. Set it to the allowed Clerk user ids.")
    return origins
