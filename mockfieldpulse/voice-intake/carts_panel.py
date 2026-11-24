"""Ferguson carts (stage E2 + E3 + E6): per-user inbound cart addresses, the inbound email
webhook, each user's own cart records, (E3) linking a cart to a FieldPulse customer and
(E6) queueing the fill of the customer's EXISTING estimate (plan / choose estimate / apply /
undo). NO FieldPulse I/O for E6 here: it runs in the worker
(fieldpulse_sync.fill_cart_estimate); this module only queues it and shows its record. The only FieldPulse
call is the READ-ONLY customer list through customer_source.list_customers()
(FIELDPULSE_READ_*, GET only): in the worker for the auto-match, and in the manual
link request to check the picked customer exists (same bounded read as /app/customers).

Entry points, each returning (http_status, json_body) so the routes in
orchestrator.py stay one-liners:

    inbound_guard(secret)                               config + secret check (route runs it before the limiter)
    receive_inbound(secret, content_length, read_body)   POST /inbound/cart (public)
    cart_address(user_id)                                GET  /carts/address
    list_carts(user_id, offset, limit)                   GET  /carts
    cart_detail(user_id, cart_id)                        GET  /carts/<id>
    delete_cart(user_id, cart_id)                        DELETE /carts/<id>
    request_match(user_id, cart_id)                      POST /carts/<id>/match (E3, -> 202)
    link_customer(user_id, cart_id, body)                POST /carts/<id>/customer (E3)
    request_fill(user_id, cart_id, action, body)         POST /carts/<id>/fill[/estimate|/apply|/undo]
                                                         (E6, -> 202; /send is an alias of /fill)
    match_cart(user_id, cart_id)                         the worker's auto-match (E3)

Customer match (E3): exactly ONE customer whose display name equals the cart's
project name after normalize_name (case, extra spaces, punctuation) -> 'linked',
match "auto". Zero or several -> stays 'needs_customer' with a plain reason. Never
fuzzy. A search error -> 'needs_customer', "Couldn't search FieldPulse", Retry.
A manual link / relink is allowed only while status is in RELINKABLE.

Hidden in here: the shared-secret check, size caps, the alias rules (from the
Clerk first name, else the email local part; reserved words; collisions -> 2, 3,
...), the two accept paths (accepted_sender: Ferguson direct = header From
@fergusonhome.com + DMARC pass for exactly that domain in our receiver's topmost
Authentication-Results, envelope ignored; user forward = envelope sender is one of
the user's VERIFIED Clerk emails, cached briefly, + sender_authenticated; header
shape verified 2026-11-12 on a real Ferguson email), the duplicate-forward rule
(same raw bytes for the same user = the existing cart), storing the raw .eml in
R2 (ferguson-carts/<user>/<uuid>.eml) and parsing it with the pure
ferguson_cart.parse_cart_email (fast, in-request; any exception -> stored with
ok=false). Every cart query is scoped to the signed-in user.

Inbound drops (decision, E2): unknown alias, wrong domain, sender not allowed and
failed authentication all answer 202 {"status": "dropped", "reason": <code>} and
store nothing. Only our Cloudflare Email Worker (it holds the secret) sees that
answer; it must drop silently, never bounce, so a stranger can't probe which
aliases exist. Logs carry the fixed reason code only: no addresses, no content.
"""

from __future__ import annotations

import base64
import binascii
import email.parser
import email.policy
import email.utils
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import unicodedata
import uuid
from decimal import Decimal

import customer_source
import jobs
import queue_setup
import storage
from admin_panel import scrub
from documents_panel import customer_display_name
from ferguson_cart import normalize_name, parse_cart_email
from observability import report

logger = logging.getLogger("voice_intake.carts_panel")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

FERGUSON_DOMAIN = "fergusonhome.com"     # exact; never a parent/child/look-alike
DEFAULT_DOMAIN = "voiceconsult.app"
DEFAULT_AUTHSERV_ID = "mx.cloudflare.net"
MAX_RAW_BYTES = 5 * 1024 * 1024                    # the decoded email
MAX_BODY_BYTES = MAX_RAW_BYTES * 4 // 3 + 64 * 1024  # base64 + the JSON around it
RESERVED_ALIASES = frozenset((
    "admin", "support", "postmaster", "abuse", "noreply", "no-reply", "root", "info",
    "carts", "mail"))
ALIAS_RE = re.compile(r"^[a-z0-9.-]{1,40}\Z")
CANT_READ = "Couldn't read this email."
MAX_PAGE = 100
DEFAULT_PAGE = 50
_ALIAS_TRIES = 99
_PROFILE_TTL_S = 300
_ADDRESS_RE = re.compile(r"^[^@\s<>\"]{1,64}@[a-z0-9.-]{1,253}\Z")
_CART_ID_RE = re.compile(r"^cart_[0-9a-f]{12}\Z")


class ProfileError(Exception):
    """The Clerk user could not be read (network, Clerk down, unknown user)."""


# --- config (read at call time) ---------------------------------------------------

def _env(name, default=None):
    v = (os.environ.get(name) or "").strip()
    return v or default


def inbound_domain():
    return _env("INBOUND_EMAIL_DOMAIN", DEFAULT_DOMAIN).lower()


# --- Clerk profile (first name + verified emails), cached briefly -----------------

_profiles = {}
_profiles_lock = threading.Lock()


def _load_clerk_profile(user_id):
    """{"first_name", "primary_email", "emails": [verified, lowercased]} from Clerk.
    Same SDK and secret the orchestrator verifies sessions with; bounded (5 s)."""
    from clerk_backend_api import Clerk
    secret = _env("CLERK_SECRET_KEY")
    if not secret:
        raise ProfileError("CLERK_SECRET_KEY is not set")
    try:
        user = Clerk(bearer_auth=secret, timeout_ms=5000).users.get(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - any SDK/network error = profile unavailable
        raise ProfileError(type(exc).__name__) from exc
    emails, primary = [], None
    for e in getattr(user, "email_addresses", None) or []:
        addr = getattr(e, "email_address", None)
        if not isinstance(addr, str) or not addr.strip():
            continue
        addr = addr.strip().lower()
        if getattr(e, "id", None) and e.id == getattr(user, "primary_email_address_id", None):
            primary = addr
        status = getattr(getattr(e, "verification", None), "status", None)
        status = getattr(status, "value", status)
        if isinstance(status, str) and status.lower() == "verified":
            emails.append(addr)
    first = getattr(user, "first_name", None)
    return {"first_name": first if isinstance(first, str) else None,
            "primary_email": primary or (emails[0] if emails else None),
            "emails": emails}


def _profile(user_id):
    now = time.monotonic()
    with _profiles_lock:
        hit = _profiles.get(user_id)
        if hit and hit[0] > now:
            return hit[1]
    prof = _load_clerk_profile(user_id)
    with _profiles_lock:
        _profiles[user_id] = (now + _PROFILE_TTL_S, prof)
    return prof


# --- aliases -------------------------------------------------------------------------

def alias_base(text):
    """'José Smith' -> 'josesmith'; only [a-z0-9.-], no leading/trailing/double
    dots or hyphens, <= 40 chars. '' when nothing usable is left."""
    if not isinstance(text, str):
        return ""
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9.-]+", "", t)
    t = re.sub(r"[.-]{2,}", lambda m: m.group(0)[0], t)
    return t.strip(".-")[:40].strip(".-")


def alias_candidates(first_name, email_addr):
    """base, base2, base3, ... (never a reserved word, always ALIAS_RE)."""
    base = alias_base(first_name)
    if not base and isinstance(email_addr, str) and "@" in email_addr:
        base = alias_base(email_addr.rsplit("@", 1)[0])
    base = base or "user"
    for n in range(1, _ALIAS_TRIES + 1):
        if n == 1:
            alias = base
        else:
            suffix = str(n)
            alias = (base[:40 - len(suffix)].rstrip(".-") or "user") + suffix
        if alias not in RESERVED_ALIASES and ALIAS_RE.match(alias):
            yield alias


def cart_address(user_id):
    """The user's inbound address; the alias is created on first use."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    alias = jobs.get_cart_alias(user_id)
    if alias is None:
        try:
            prof = _profile(user_id)
        except ProfileError as exc:
            logger.error("Cart address: Clerk profile unavailable (%s)", exc)
            report(exc, "Clerk profile lookup failed (cart address)")
            return 503, {"error": "Couldn't create your cart address right now. "
                                  "Try again shortly."}
        alias = jobs.ensure_cart_alias(
            user_id, alias_candidates(prof.get("first_name"), prof.get("primary_email")))
    return 200, {"address": f"{alias}@{inbound_domain()}"}


# --- sender authentication (header shape verified 2026-11-12, real Ferguson email) ---

def _strip_comments(text):
    for _ in range(3):                      # RFC 5322 comments may nest
        text = re.sub(r"\([^()]*\)", " ", text)
    return text


def _parse_auth_results(value):
    """'mx.example; spf=pass smtp.mailfrom=a@b.c; dkim=pass header.d=b.c' ->
    ('mx.example', [('spf', 'pass', {'smtp.mailfrom': 'a@b.c'}), ...]).
    Comments in parentheses are removed first (Cloudflare's hold '@' and ':'), the
    same method may appear more than once (Cloudflare writes two spf= results: helo
    and mailfrom), values may hold '+', '=' and '/' (only the first '=' splits)."""
    text = " ".join(_strip_comments(str(value)).split())
    parts = [p.strip() for p in text.split(";")]
    head = parts[0].split()
    servid = head[0].lower() if head else ""
    results = []
    for p in parts[1:]:
        toks = p.split()
        if not toks or "=" not in toks[0]:
            continue
        method, _, result = toks[0].partition("=")
        props = {}
        for t in toks[1:]:
            k, eq, v = t.partition("=")
            if eq:
                props[k.lower()] = v.strip('"').lower()
        results.append((method.lower(), result.lower(), props))
    return servid, results


def _domain_of(value):
    d = (value or "").rsplit("@", 1)[-1].strip().strip(".").lower()
    return d if "." in d else ""


def _trusted_results(headers, authserv_id):
    """The results of the TOPMOST Authentication-Results header written by our
    receiver (authserv-id == `authserv_id`), or [] when there is none. Lower
    headers with the same id are ignored (a sender can write those)."""
    trusted = (authserv_id or "").strip().lower()
    for value in headers.get_all("Authentication-Results") or []:
        servid, results = _parse_auth_results(value)
        if servid == trusted:
            return results
    return []


def sender_authenticated(headers, sender, authserv_id):
    """True when our receiver's topmost Authentication-Results header shows
    spf=pass for the sender's domain (smtp.mailfrom), dkim=pass for it (header.d /
    header.i, the domain or a parent of it) or dmarc=pass for it (header.from),
    and no dmarc=fail for it. This proves the DOMAIN only; the forward path calls
    it with the message's header From (F-108), whose mailbox must itself be one
    of the user's verified emails.
    Header shape verified 2026-11-12 on a real Ferguson email via Cloudflare."""
    sender_domain = _domain_of(sender)
    if not sender_domain:
        return False
    results = _trusted_results(headers, authserv_id)
    if any(m == "dmarc" and r == "fail" and _domain_of(p.get("header.from")) == sender_domain
           for m, r, p in results):
        return False
    for method, result, props in results:
        if result != "pass":
            continue
        if method == "spf" and _domain_of(props.get("smtp.mailfrom")) == sender_domain:
            return True
        if method in ("dkim", "dmarc"):
            keys = ("header.d", "header.i") if method == "dkim" else ("header.from",)
            for k in keys:
                d = _domain_of(props.get(k))
                if d and (sender_domain == d or sender_domain.endswith("." + d)):
                    return True
    return False


def _header_from(headers):
    """The ONE address in the message's From: header (lowercased), else None
    (missing, several From headers, several addresses, unparseable)."""
    values = headers.get_all("From") or []
    if len(values) != 1:
        return None
    pairs = email.utils.getaddresses([str(values[0])])
    if len(pairs) != 1:
        return None
    return _address(pairs[0][1])


def ferguson_direct(headers, authserv_id):
    """The header From address when the email comes straight from Ferguson, else None:
    From is @fergusonhome.com (exact domain) AND our receiver's topmost
    Authentication-Results has dmarc results for header.from=fergusonhome.com, all
    pass (DMARC pass binds the visible From to an authenticated domain). The envelope
    sender is ignored (Ferguson's is a bounces+...@em9668.fergusonhome.com address)."""
    sender = _header_from(headers)
    if sender is None or sender.rsplit("@", 1)[1] != FERGUSON_DOMAIN:
        return None
    dmarc = [r for m, r, props in _trusted_results(headers, authserv_id)
             if m == "dmarc" and props.get("header.from") == FERGUSON_DOMAIN]
    return sender if dmarc and all(r == "pass" for r in dmarc) else None


# --- inbound webhook -------------------------------------------------------------------

def _address(value):
    """'a@b.c' (lowercased) or None. Accepts 'Name <a@b.c>' too."""
    if not isinstance(value, str) or len(value) > 512:
        return None
    addr = email.utils.parseaddr(value)[1].strip().lower()
    return addr if _ADDRESS_RE.match(addr) else None


def _drop(code):
    logger.info("Inbound cart email dropped: %s", code)
    return 202, {"status": "dropped", "reason": code}


def _jsonable(v):
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if v is None or isinstance(v, (str, bool, int, float)):
        return v
    return str(v)


def _read_cart(raw):
    """parse_cart_email (never raises by contract; guarded anyway) -> JSON-safe dict."""
    try:
        parsed = parse_cart_email(raw)
        if not isinstance(parsed, dict):
            raise TypeError("parser returned a non-dict")
        return _jsonable(parsed)
    except Exception as exc:  # noqa: BLE001 - untrusted input never fails the request
        logger.error("Cart email parse raised %s", type(exc).__name__)
        return {"project_name": None, "pricing_expires": None, "subtotal": None,
                "items": [], "checks": [CANT_READ], "ok": False}


def accepted_sender(user_id, envelope_sender, headers):
    """(sender_to_store, None) when accepted, else (None, drop_code). Two paths:
    1. Ferguson direct (ferguson_direct): no Clerk lookup, envelope ignored.
    2. User forward: envelope sender is one of the user's VERIFIED Clerk emails AND
       the message has exactly ONE header From address that is ALSO one of them AND
       that From's domain is authenticated (sender_authenticated). The authenticated
       From mailbox is what gets stored. (F-108: domain-only DKIM/DMARC for the
       envelope address let a signed message from ANOTHER mailbox at the same
       provider in; binding the From mailbox closes that. Residual: a provider that
       lets its users sign any From in its domain; DMARC can't tell those apart.)
    Drop codes: 'sender_not_allowed' (not Ferguson, envelope not one of the user's
    emails) or 'auth_failed' (envelope is the user's, but the From is missing /
    ambiguous / someone else / not authenticated, or the From claims
    fergusonhome.com but DMARC didn't pass). ProfileError when the user's emails
    can't be read."""
    authserv = _env("INBOUND_AUTHSERV_ID", DEFAULT_AUTHSERV_ID)
    direct = ferguson_direct(headers, authserv)
    if direct:
        return direct, None
    emails = _profile(user_id)["emails"]
    if envelope_sender in emails:
        claimed = _header_from(headers)
        if claimed in emails and sender_authenticated(headers, claimed, authserv):
            return claimed, None
        return None, "auth_failed"
    claimed = _header_from(headers)
    if claimed and claimed.rsplit("@", 1)[1] == FERGUSON_DOMAIN:
        return None, "auth_failed"
    return None, "sender_not_allowed"


def inbound_guard(secret):
    """The webhook's config + shared-secret check: None when it passes, else
    (503, not configured) | (401, unauthorized). The route runs it BEFORE the rate
    limiter (F-120), and receive_inbound runs it again first thing."""
    expected = _env("INBOUND_EMAIL_SECRET")
    if not expected:
        return 503, {"error": "Inbound email is not configured."}
    if not isinstance(secret, str) or not hmac.compare_digest(
            secret.encode("utf-8"), expected.encode("utf-8")):
        logger.warning("Inbound cart email refused: bad secret")
        return 401, {"error": "unauthorized"}
    return None


def receive_inbound(secret, content_length, read_body):
    """POST /inbound/cart, called only by our Cloudflare Email Worker (E5).
    `read_body()` returns the request body bytes (called only after the secret
    and size checks)."""
    refused = inbound_guard(secret)
    if refused:
        return refused
    if content_length is None:
        return 411, {"error": "Content-Length is required."}
    if content_length > MAX_BODY_BYTES:
        return 413, {"error": "The email is larger than 5 MB."}

    try:
        body = json.loads(read_body() or b"")
    except (ValueError, UnicodeDecodeError):
        return 400, {"error": "The body must be JSON."}
    if not isinstance(body, dict) or not all(
            isinstance(body.get(k), str) for k in ("to", "from", "raw_b64")):
        return 400, {"error": "'to', 'from' and 'raw_b64' are required strings."}
    try:
        raw = base64.b64decode(body["raw_b64"], validate=True)
    except (binascii.Error, ValueError):
        return 400, {"error": "'raw_b64' is not base64."}
    if len(raw) > MAX_RAW_BYTES:
        return 413, {"error": "The email is larger than 5 MB."}
    if not raw:
        return 400, {"error": "The email is empty."}

    to, sender = _address(body["to"]), _address(body["from"])
    if to is None or sender is None:
        return _drop("bad_address")
    local, _, domain = to.rpartition("@")
    if domain != inbound_domain():
        return _drop("wrong_domain")
    user_id = jobs.get_cart_alias_user(local) if ALIAS_RE.match(local) else None
    if user_id is None:
        return _drop("unknown_alias")
    headers = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw)
    try:
        sender, refused = accepted_sender(user_id, sender, headers)
    except ProfileError as exc:
        logger.error("Inbound cart email: Clerk profile unavailable (%s)", exc)
        report(exc, "Clerk profile lookup failed (inbound cart)")
        return 503, {"status": "retry", "reason": "user_lookup_failed"}
    if refused:
        return _drop(refused)

    sha = hashlib.sha256(raw).hexdigest()
    existing = jobs.find_cart_by_sha(user_id, sha)
    if existing:
        logger.info("[%s] inbound cart email is a duplicate", existing["id"])
        return 202, {"status": "duplicate", "cart_id": existing["id"]}

    parsed = _read_cart(raw)
    message_id = headers.get("Message-ID")
    message_id = re.sub(r"[\x00-\x1f\x7f]", "", str(message_id))[:300] if message_id else None
    owner = re.sub(r"[^A-Za-z0-9_-]", "_", user_id)[:64]
    key = f"{storage.CART_PREFIX}{owner}/{uuid.uuid4()}.eml"
    try:
        storage.put_bytes(key, raw, "message/rfc822")
    except storage.StorageError as exc:
        logger.error("Inbound cart email: R2 put failed")
        report(exc, "R2 put failed (inbound cart)")
        return 503, {"status": "retry", "reason": "storage_unavailable"}

    warnings = [str(c)[:500] for c in parsed.get("checks") or []][:100]
    project = parsed.get("project_name")
    cart, created = jobs.create_ferguson_cart(
        user_id, local, sender, message_id, key, sha, parsed, bool(parsed.get("ok")),
        warnings, project[:255] if isinstance(project, str) else None)
    if not created:                          # the same email raced in: keep the first
        _remove_raw(cart["id"] if cart else None, key)
        return 202, {"status": "duplicate", "cart_id": cart["id"] if cart else None}
    logger.info("[%s] inbound cart email stored (ok=%s)", cart["id"], cart["ok"])
    try:                                     # E3: match in the worker, never in here
        _start_match(user_id, cart["id"])
    except Exception as exc:  # noqa: BLE001 - the cart is stored; Retry match recovers
        logger.error("[%s] could not start the customer match (%s)", cart["id"],
                     type(exc).__name__)
        report(exc, "Could not start cart match (inbound)", job_id=cart["id"])
    return 202, {"status": "stored", "cart_id": cart["id"]}


# --- the user's carts (Clerk routes) ---------------------------------------------------

def _int(v, default):
    if v is None or v == "":
        return default
    return int(v)


def list_carts(user_id, offset=0, limit=DEFAULT_PAGE):
    """This user's carts, newest first, compact."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    try:
        offset = max(0, _int(offset, 0))
        limit = max(1, min(_int(limit, DEFAULT_PAGE), MAX_PAGE))
    except (TypeError, ValueError):
        return 400, {"error": "'offset' and 'limit' must be integers"}
    page = jobs.list_ferguson_carts(user_id, offset=offset, limit=limit)
    items = [{
        "id": r["id"], "received_at": r.get("received_at"),
        "project_name": r.get("project_name"), "item_count": r.get("item_count"),
        "subtotal": r.get("subtotal"), "ok": bool(r.get("ok")),
        "warning_count": r.get("warning_count") or 0, "status": r.get("status"),
        "customer_name": r.get("customer_name"), "match_state": r.get("match_state"),
        "fieldpulse_state": fp_state(r.get("fieldpulse_status"), r.get("fieldpulse_at"),
                                     r.get("superseded_by")),
        "fill_state": fill_pill(r.get("fill_state"), r.get("fill_at"), r.get("fill_pending_at"),
                                bool(r.get("fill_applied"))),
        "superseded_by": r.get("superseded_by"),
    } for r in page["items"]]
    return 200, scrub({"items": items, "total": page["total"], "offset": offset,
                       "limit": limit})


def _not_found():
    return 404, {"error": "Cart not found."}


def cart_detail(user_id, cart_id):
    """One cart of this user: the parsed cart, warnings, status. No R2 key, no sender."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    if not isinstance(cart_id, str) or not _CART_ID_RE.match(cart_id):
        return _not_found()
    cart = jobs.get_ferguson_cart(user_id, cart_id)
    if cart is None:
        return _not_found()
    return 200, _detail(cart)


def _detail(cart):
    p = cart.get("parsed") or {}
    items = [it for it in p.get("items") or [] if isinstance(it, dict)]
    types = p.get("item_types")
    m = cart.get("customer_match") if isinstance(cart.get("customer_match"), dict) else {}
    c = cart.get("customer") if isinstance(cart.get("customer"), dict) else None
    status = cart.get("status")
    return scrub({
        "id": cart["id"], "received_at": cart.get("received_at"),
        "status": status, "ok": cart.get("ok"),
        "warnings": cart.get("warnings") or [],
        "project_name": cart.get("project_name"),
        "customer": {k: c.get(k) for k in _SNAPSHOT_KEYS} if c else None,
        "match": m.get("match"), "match_state": m.get("state"),
        "match_reason": m.get("reason"), "match_at": m.get("at"),
        "can_link": status in RELINKABLE,
        "can_match": status == "needs_customer",
        "relink_note": SENT_NO_RELINK if status == "sent" else None,
        "superseded_by": cart.get("superseded_by"),
        "fieldpulse": _fp_view(cart),
        "fill": _fill_view(cart),
        "cart": {"pricing_expires": p.get("pricing_expires"), "subtotal": p.get("subtotal"),
                 # item_types: None until the worker decided the types (right before the
                 # first send); then {source: ai|unavailable, at} and each item_type is a
                 # type or None (= "Type couldn't be identified").
                 "item_types": types if isinstance(types, dict) else None,
                 "items": [{k: it.get(k) for k in (
                     "room", "brand", "model", "finish", "quantity", "unit_price",
                     "product_url", "image_url", "item_type")} for it in items]},
    })


def _remove_raw(cart_id, key):
    """Best-effort R2 delete of the raw email: 'deleted' | 'failed'."""
    try:
        storage.delete_audio(key)          # generic R2 object delete (bounded client)
        return "deleted"
    except Exception as exc:  # noqa: BLE001 - never undo the DB delete
        logger.error("[%s] raw cart email was not removed from R2 (%s)", cart_id or "-",
                     type(exc).__name__)
        report(exc, "R2 cart email delete failed", job_id=cart_id)
        return "failed"


def delete_cart(user_id, cart_id):
    """Delete the row, then the raw email in R2 (best effort). Never FieldPulse."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    if not isinstance(cart_id, str) or not _CART_ID_RE.match(cart_id):
        return _not_found()
    # F-132: never while a fill action is queued/running or a write is unconfirmed (its
    # recovery record lives on the cart). The view check gives the plain answer; the
    # delete itself re-checks the job lease + unconfirmed write in the same statement.
    own = _own_cart(user_id, cart_id)
    if own is None:
        return _not_found()
    blocked = _fill_view(own)["delete_blocked"]
    if blocked:
        return 409, {"error": blocked}
    from fieldpulse_sync import FILL_UNRESOLVED
    try:
        cart = jobs.delete_ferguson_cart(user_id, cart_id, unresolved=FILL_UNRESOLVED)
    except jobs.CartFillBusy:
        return 409, {"error": FILL_DELETE_BUSY}
    if cart is None:
        return _not_found()
    file_status = _remove_raw(cart_id, cart["raw_key"]) if cart.get("raw_key") else "none"
    logger.info("[%s] cart deleted (file %s)", cart_id, file_status)
    return 200, {"deleted": True, "id": cart_id, "file": file_status}


# --- customer match + link (stage E3; reads only, never a FieldPulse write) -------------

# Statuses a cart's customer may be (re)linked from. E4 adds sending | sent | failed and
# decides which of those may still be relinked; set_cart_customer never touches others.
RELINKABLE = ("needs_customer", "linked")
_SNAPSHOT_KEYS = ("id", "display_name", "first_name", "last_name", "phone", "email",
                  "company_name", "address")
_CUSTOMER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SEARCH_FAILED = "Couldn't search FieldPulse. Try matching again."
QUEUE_FAILED = "Couldn't start matching. Try matching again."
PENDING = "Looking for a FieldPulse customer with this project's name..."
NO_PROJECT = "This cart has no project name to match. Link a customer by hand."
LINKED_BY_HAND = "Linked by hand."
NOT_READ_NOTE = " This cart couldn't be read completely: check it before it is sent."


def _snapshot(c):
    """The picked/matched customer as stored on the cart (customer_source fields)."""
    snap = {k: c.get(k) for k in _SNAPSHOT_KEYS}
    snap["display_name"] = customer_display_name(c)
    return snap


def _quote(name):
    name = " ".join(str(name).split())
    return "\u201c" + (name[:120] + "..." if len(name) > 120 else name) + "\u201d"


def find_by_name(customers, project_name):
    """(customer or None, reason). Exactly one display-name match after normalize_name
    -> that customer; zero or several -> None with a plain reason. Never fuzzy."""
    key = normalize_name(project_name)
    if not key:
        return None, NO_PROJECT
    hits = [c for c in customers or [] if isinstance(c, dict) and c.get("id") is not None
            and normalize_name(customer_display_name(c)) == key]
    if len(hits) == 1:
        return hits[0], f"Matched by name: {_quote(project_name)}."
    if not hits:
        return None, f"No FieldPulse customer named {_quote(project_name)}."
    return None, (f"{len(hits)} customers match {_quote(project_name)}. "
                  "Link the right one by hand.")


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _match_info(how, state, reason):
    return {"match": how, "state": state, "reason": reason, "at": _now()}


def _start_match(user_id, cart_id):
    """Mark the cart 'pending' and queue the worker match. True if queued; a queue
    failure leaves the cart needs_customer with QUEUE_FAILED (Retry recovers).
    None when the cart isn't (any more) waiting for a customer."""
    if jobs.set_cart_customer(user_id, cart_id, None, _match_info(None, "pending", PENDING),
                              only_from=("needs_customer",)) is None:
        return None
    try:
        queue_setup.enqueue_cart_match(user_id, cart_id)
        return True
    except Exception as exc:  # noqa: BLE001 - Redis down etc.
        logger.error("[%s] could not queue the customer match (%s)", cart_id,
                     type(exc).__name__)
        report(exc, "Could not queue cart match", job_id=cart_id)
        jobs.set_cart_customer(user_id, cart_id, None,
                               _match_info(None, "error", QUEUE_FAILED),
                               only_from=("needs_customer",))
        return False


def match_cart(user_id, cart_id):
    """The worker's auto-match (worker.match_cart_customer). One read of the customer
    list, then one conditional write that applies only while the cart still needs a
    customer (a manual link made meanwhile wins). Returns a short outcome code:
    'linked' | 'needs_customer' | 'search_failed' | 'skipped' (gone / already linked)."""
    cart = jobs.get_ferguson_cart(user_id, cart_id)
    if cart is None or cart.get("status") != "needs_customer":
        return "skipped"
    note = "" if cart.get("ok") else NOT_READ_NOTE
    project = cart.get("project_name")
    if not normalize_name(project):
        found, reason, state = None, NO_PROJECT, "done"
    else:
        try:
            customers = customer_source.list_customers()
        except Exception as exc:  # noqa: BLE001 - any read failure = "couldn't search"
            logger.error("[%s] customer search failed (%s)", cart_id, type(exc).__name__)
            report(exc, "Cart match: customer search failed", job_id=cart_id)
            found, reason, state = None, SEARCH_FAILED, "error"
        else:
            found, reason = find_by_name(customers, project)
            state = "done"
    saved = jobs.set_cart_customer(
        user_id, cart_id, _snapshot(found) if found else None,
        _match_info("auto" if found else None, state, reason + note),
        only_from=("needs_customer",))
    if saved is None:
        return "skipped"
    outcome = "linked" if found else ("search_failed" if state == "error" else "needs_customer")
    logger.info("[%s] cart match: %s", cart_id, outcome)
    if found:
        _queue_fill(user_id, cart_id, "plan")          # E6: read-only preview in the worker
    return outcome


def _url_slug(url):
    """'https://www.fergusonhome.com/some-product-name/p123' -> 'some-product-name'."""
    if not isinstance(url, str):
        return None
    m = re.match(r"^https://[^/]+/([^/?#]{1,200})/p\d+/?$", url)
    return m.group(1) if m else None


def ensure_item_types(user_id, cart_id):
    """The worker's product-type step, run right before every estimate fill job (E6: the type
    picks the estimate line a product fills; it was E4's "<Type> - <Room>" title).

    ONCE per cart: one Claude call (extractor.classify_product_types) with ONLY each line's
    brand, model, finish and product-URL slug (never the project, customer or email text),
    answers limited to ferguson_cart.ITEM_TYPES or null. The result is stored on the cart
    (parsed.items[i].item_type + parsed.item_types {source: ai|unavailable, at}) in one
    conditional write (only while no result is stored), so every later send / PUT reuses
    exactly the same titles. AI failure / no API key / timeout -> every type null,
    source 'unavailable' (titles fall back to the model; the send still goes ahead).
    Only for a cart that could fill an estimate (linked or sent, readable, has items).
    Returns 'stored' | 'exists' | 'skipped'. NEVER raises except DB errors / RQ's deadline."""
    import ferguson_cart
    from fieldpulse_sync import cart_fill_problem
    cart = jobs.get_ferguson_cart(user_id, cart_id)
    if cart is None or cart.get("status") not in ("linked", "sent"):
        return "skipped"
    parsed = cart.get("parsed") if isinstance(cart.get("parsed"), dict) else None
    if parsed is None:
        return "skipped"
    if isinstance(parsed.get("item_types"), dict):
        return "exists"
    if cart_fill_problem(cart):
        return "skipped"
    items = [it if isinstance(it, dict) else {} for it in parsed.get("items") or []]
    lines = [{"brand": it.get("brand"), "model": it.get("model"), "finish": it.get("finish"),
              "url_slug": _url_slug(it.get("product_url"))} for it in items]
    types = None
    try:
        import extractor     # here: needs ANTHROPIC_API_KEY (missing -> unavailable)
        types = extractor.classify_product_types(lines, ferguson_cart.ITEM_TYPES)
    except Exception as exc:  # noqa: BLE001 - never blocks the send
        if type(exc).__name__ == "JobTimeoutException":
            raise
        logger.warning("[%s] product types unavailable (%s)", cart_id, type(exc).__name__)
    ok = isinstance(types, list) and len(types) == len(items)
    new_items = [{**it, "item_type": ferguson_cart.item_type(types[i]) if ok else None}
                 for i, it in enumerate(items)]
    marker = {"source": "ai" if ok else "unavailable", "at": _now()}
    saved = jobs.set_cart_item_types(user_id, cart_id,
                                     {**parsed, "items": new_items, "item_types": marker})
    logger.info("[%s] product types: %s (%s)", cart_id, "stored" if saved else "exists",
                marker["source"])
    return "stored" if saved else "exists"


def _own_cart(user_id, cart_id):
    if not isinstance(cart_id, str) or not _CART_ID_RE.match(cart_id):
        return None
    return jobs.get_ferguson_cart(user_id, cart_id)


def request_match(user_id, cart_id):
    """POST /carts/<id>/match: queue the auto-match again (worker; no FieldPulse I/O here)."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    cart = _own_cart(user_id, cart_id)
    if cart is None:
        return _not_found()
    if cart.get("status") != "needs_customer":
        return 409, {"error": "This cart is already linked. Use Change customer instead."}
    queued = _start_match(user_id, cart_id)
    if queued is None:
        return 409, {"error": "This cart is already linked. Use Change customer instead."}
    if not queued:
        return 503, {"error": "Couldn't start matching right now. Try again shortly."}
    return 202, {"status": "queued", "id": cart_id}


def link_customer(user_id, cart_id, body):
    """POST /carts/<id>/customer {customer_id}: link (or relink) by hand. The id is
    checked against the read-only customer list; the stored snapshot comes from
    FieldPulse, never from the browser."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    cart = _own_cart(user_id, cart_id)
    if cart is None:
        return _not_found()
    if cart.get("status") == "sent":
        return 409, {"error": SENT_NO_RELINK}
    if cart.get("status") not in RELINKABLE:
        return 409, {"error": "This cart can't be relinked any more."}
    raw = body.get("customer_id") if isinstance(body, dict) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        raw = str(raw)
    if not isinstance(raw, str) or not _CUSTOMER_ID_RE.match(raw.strip()):
        return 400, {"error": "'customer_id' must be a FieldPulse customer id."}
    wanted = raw.strip()
    try:
        customers = customer_source.list_customers()
    except Exception as exc:  # noqa: BLE001 - shaped, never echoed
        logger.error("[%s] customer check failed (%s)", cart_id, type(exc).__name__)
        report(exc, "Cart link: customer check failed", job_id=cart_id)
        return 502, {"error": "Couldn't check the customer in FieldPulse. Try again shortly."}
    found = next((c for c in customers or [] if isinstance(c, dict)
                  and c.get("id") is not None and str(c["id"]).strip() == wanted), None)
    if found is None:
        return 400, {"error": "That FieldPulse customer wasn't found."}
    saved = jobs.set_cart_customer(
        user_id, cart_id, _snapshot(found),
        _match_info("manual", "done",
                    LINKED_BY_HAND + ("" if cart.get("ok") else NOT_READ_NOTE)),
        only_from=RELINKABLE)
    if saved is None:
        now = _own_cart(user_id, cart_id)
        if now is None:
            return _not_found()
        return 409, {"error": SENT_NO_RELINK if now.get("status") == "sent"
                     else "This cart can't be relinked any more."}
    logger.info("[%s] cart linked by hand", cart_id)
    _queue_fill(user_id, cart_id, "plan")              # E6: read-only preview in the worker
    return 200, _detail(saved)


# --- E4 records (history only since E6) ----------------------------------------------------
#
# E4 (2026-11-12..22) sent a linked cart as ONE new draft estimate + ONE material list. Mike
# rejected it; E6 below replaced it. An E4 cart that really sent ('sent') still can't be
# relinked (its draft estimate / list stay on the first customer), and its last record stays
# readable (`fieldpulse` in the detail, list pill fieldpulse_state). Nothing sends it again.

SENT_NO_RELINK = ("This cart was already sent to FieldPulse, so its customer can't be "
                  "changed: the draft estimate and material list would stay on the first "
                  "customer. Delete them in FieldPulse if they are on the wrong customer.")
_STALE_SENDING_S = 300
FP_LABELS = {"not_sent": "Not sent", "queued": "Queued", "sending": "Sending…",
             "dry_run": "Dry run", "held": "Held (dry run)", "sent": "Sent",
             "attention": "Needs attention", "refused": "Needs fixing",
             "superseded": "Replaced by a newer cart"}
_FP_ATTENTION = ("failed", "unknown", "needs_config")


def _age_s(iso):
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds()
    except (TypeError, ValueError):
        return None


def fp_state(raw, at=None, superseded_by=None):
    """The E4 record's state: not_sent | queued | sending | dry_run | held | sent | attention |
    refused | superseded (history only since E6)."""
    if superseded_by:
        return "superseded"
    if raw == "sending":
        age = _age_s(at)
        return "sending" if age is not None and age <= _STALE_SENDING_S else "attention"
    if raw in _FP_ATTENTION:
        return "attention"
    if raw in ("queued", "dry_run", "held", "sent", "refused"):
        return raw
    return "not_sent"


def _fp_view(cart):
    """The cart's old E4 send record, read-only (None when it never had one)."""
    rec = cart.get("fieldpulse") if isinstance(cart.get("fieldpulse"), dict) else None
    if not rec:
        return None
    state = fp_state(rec.get("status"), rec.get("at"), cart.get("superseded_by"))
    steps = rec.get("steps") if isinstance(rec.get("steps"), dict) else {}
    return {
        "state": state, "label": FP_LABELS[state], "raw_status": rec.get("status"),
        "message": rec.get("message"), "error": rec.get("error"), "mode": rec.get("mode"),
        "updated_at": rec.get("at"), "estimate_id": rec.get("estimate_id"),
        "list_id": rec.get("list_id"),
        "steps": {k: v for k, v in steps.items() if isinstance(v, dict)},
        "history": cart.get("fieldpulse_history") or [],
    }


# --- fill the customer's existing estimate (stage E6; the worker does all FieldPulse I/O) ---
#
# fieldpulse_sync.fill_cart_estimate: plan (read-only preview) after every link and on "Check
# again"; the user picks an estimate when the rule can't; Apply changes ONLY the planned lines'
# description + unit_cost ("my price") through the cart write-mode gate; Undo puts the saved
# copy back. Here: validate the request against the stored record, mark it pending, queue it.

FILL_ROUTES = {"plan": "plan", "estimate": "plan", "apply": "apply", "undo": "undo"}
FILL_PILLS = {"not_filled": "Not filled", "working": "Checking…", "preview": "Preview ready",
              "applied": "Applied", "attention": "Needs attention"}
_FILL_STALE_S = 300
_FILL_PREVIEW = ("preview", "dry_run")
_FILL_ATTENTION = ("needs_estimate", "no_estimate", "attention", "refused", "needs_config",
                   "failed")
FILL_BUSY_NOTE = "Another action for this cart is still running. Wait a moment and try again."
FILL_DELETE_BUSY = ("Can't delete this cart while it is changing your estimate. Wait a minute, "
                    "then try again.")
FILL_DELETE_UNRESOLVED = ("Can't delete this cart yet: a change it sent to FieldPulse isn't "
                          "confirmed. Press Check again first (this cart keeps the saved copy).")
FILL_REVIEW_NOTE = "This page is out of date. Review the estimate again (Refresh), then press the button again."


def _body_str(body, key):
    v = body.get(key) if isinstance(body, dict) else None
    return v if isinstance(v, str) and 0 < len(v) <= 64 else None


def _body_int(body, key):
    v = body.get(key) if isinstance(body, dict) else None
    if isinstance(v, str) and v.strip().isdigit() and len(v.strip()) <= 18:
        v = int(v.strip())
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _fresh(iso):
    age = _age_s(iso)
    return age is not None and age <= _FILL_STALE_S


def fill_pill(state, at=None, pending_at=None, applied=False):
    """The app's E6 state for a cart: not_filled | working | preview | applied | attention.
    `applied` = True ONLY for a write a real post-write check confirmed (applied.status
    "applied", F-126); an unconfirmed one is never shown as Applied."""
    if pending_at and _fresh(pending_at):
        return "working"
    if state == "applying":
        return "working" if _fresh(at) else "attention"
    if state in _FILL_PREVIEW:
        # A re-check after Apply (the change is still in FieldPulse, Undo still offered).
        return "applied" if applied and state == "preview" else "preview"
    if state == "applied":
        return "applied"
    if state in _FILL_ATTENTION:
        return "attention"
    return "not_filled"


def _fill_view(cart):
    rec = cart.get("estimate_fill") if isinstance(cart.get("estimate_fill"), dict) else {}
    pending = rec.get("pending") if isinstance(rec.get("pending"), dict) else None
    busy = bool(pending and _fresh(pending.get("at")))
    state = rec.get("state")
    applied = rec.get("applied") if isinstance(rec.get("applied"), dict) else None
    from fieldpulse_sync import FILL_UNRESOLVED
    unresolved = bool(applied and applied.get("status") in FILL_UNRESOLVED)
    pill = fill_pill(state, rec.get("at"), pending.get("at") if pending else None,
                     bool(applied and applied.get("status") == "applied"))
    if unresolved and pill in ("preview", "applied"):
        pill = "attention"          # an unconfirmed write is never hidden by a preview
    plan = rec.get("plan") if isinstance(rec.get("plan"), dict) else None
    linked = cart.get("status") in ("linked", "sent")
    from fieldpulse_sync import cart_fill_problem
    problem = cart_fill_problem(cart) if linked else None
    working = busy or pill == "working"
    can_apply = bool(linked and not problem and not working and plan and state in
                     ("preview", "dry_run", "refused", "failed") and rec.get("preview_id")
                     and isinstance(rec.get("estimate"), dict) and not unresolved
                     and (plan.get("change_count") or plan.get("ambiguous")
                          or plan.get("matched")))
    # R3 (F-127/F-128): after_updated_at exists only after a read-back in the same job as the
    # app's own write; the worker also re-checks the estimate still has exactly that.
    can_undo = bool(linked and not working and applied and applied.get("snapshot_id")
                    and applied.get("after_updated_at"))
    # No Undo possible for a write that isn't confirmed (or was edited since): Mike fixes it by
    # hand, with the lines' values from before the change shown.
    fix_by_hand = bool(applied and not can_undo and not working
                       and (unresolved or applied.get("edited_since")))
    return {
        "state": pill, "label": FILL_PILLS[pill], "raw_state": state,
        "message": rec.get("message"), "error": rec.get("error"), "mode": rec.get("mode"),
        "updated_at": rec.get("at"), "busy": working,
        "pending": pending.get("action") if busy else None,
        "estimate": rec.get("estimate") if isinstance(rec.get("estimate"), dict) else None,
        "candidates": ([c for c in rec.get("candidates") or [] if isinstance(c, dict)]
                       if state == "needs_estimate" else []),
        "plan": plan,
        "preview_id": rec.get("preview_id"),
        # The estimate a write was made on (Undo's target: NOT `estimate` after a relink, F-123).
        "applied": ({k: applied.get(k) for k in ("estimate_id", "at", "status", "checked",
                                                  "as_planned", "side_changes", "snapshot_id",
                                                  "mode", "estimate", "customer_id",
                                                  "customer_name", "saved_lines",
                                                  "edited_changes")}
                    if applied else None),
        "verified": bool(applied and applied.get("status") == "applied"),
        "problem": problem,
        "can_check": bool(linked and not problem and not working),
        "can_choose": bool(linked and not working and state == "needs_estimate"),
        "can_apply": can_apply,
        "can_undo": can_undo,
        "fix_by_hand": fix_by_hand,
        # F-132: why Delete is refused right now (None = allowed).
        "delete_blocked": (FILL_DELETE_BUSY if working
                           else FILL_DELETE_UNRESOLVED if unresolved else None),
        "last": rec.get("last") if isinstance(rec.get("last"), dict) else None,
        "history": [h for h in rec.get("history") or [] if isinstance(h, dict)],
    }


def _queue_fill(user_id, cart_id, action, choices=None, expect=None):
    """Mark the request pending and queue the worker job. Best effort: a queue failure is
    logged and the pending mark cleared (the user's buttons recover)."""
    from datetime import datetime, timezone
    jobs.set_cart_fill_pending(user_id, cart_id,
                               {"action": action, "at": datetime.now(timezone.utc).isoformat()})
    try:
        queue_setup.enqueue_cart_fill(user_id, cart_id, action, choices, expect)
        return True
    except Exception as exc:  # noqa: BLE001 - Redis down etc.
        logger.error("[%s] could not queue the estimate %s (%s)", cart_id, action,
                     type(exc).__name__)
        report(exc, "Could not queue cart estimate fill", job_id=cart_id)
        jobs.set_cart_fill_pending(user_id, cart_id, None)
        return False


def _choices(body, plan):
    """{ref: key | "skip"} from the request, checked against the stored plan -> (choices,
    error). A product shown as "Which line?" OR (E6b) a matched one may go on ANY fillable
    line (plan["lines"], never the Final Price Adjustment; a plan stored before E6b: an
    ambiguous product's candidates only, matched products can't be moved) or "skip". The
    resulting placement (matched products not picked stay on their line; a moved one frees
    its line) must put at most one product on each line."""
    raw = body.get("choices") if isinstance(body, dict) else None
    if raw is None:
        return {}, None
    if not isinstance(raw, dict) or len(raw) > 200:
        return None, "'choices' must map each product to a line or \"skip\"."
    plan = plan or {}
    lines = plan.get("lines")
    every = ({c.get("key") for c in lines if isinstance(c, dict) and c.get("key")}
             if isinstance(lines, list) else None)
    options = {a["product"]["ref"]: (every if every is not None else
                                     {c.get("key") for c in a.get("candidates") or []
                                      if isinstance(c, dict)})
               for a in plan.get("ambiguous") or []
               if isinstance(a, dict) and isinstance(a.get("product"), dict)}
    placed = {}                 # matched product ref -> its line, before the picks
    for m in plan.get("matched") or []:
        if isinstance(m, dict) and isinstance(m.get("product"), dict):
            ref = m["product"].get("ref")
            placed[ref] = m.get("key")
            if every is not None:
                options[ref] = every
    out = {}
    for ref, pick in raw.items():
        if not isinstance(ref, str) or ref not in options:
            return None, "A line was picked for a product that can't take one. Check again."
        if pick in (None, ""):
            continue
        if pick != "skip" and (not isinstance(pick, str) or pick not in options[ref]):
            return None, "A picked line isn't one of the choices. Check again."
        out[ref] = pick
    final = [out.get(ref, key) for ref, key in placed.items()]
    final += [pick for ref, pick in out.items() if ref not in placed]
    used = [k for k in final if k and k != "skip"]
    if len(used) != len(set(used)):
        return None, "Two products can't fill the same line. Pick a different line or Skip."
    return out, None


def request_fill(user_id, cart_id, action, body=None):
    """POST /carts/<id>/fill (plan = "Check again"), /fill/estimate {estimate_id},
    /fill/apply {choices}, /fill/undo -> 202 queued. No FieldPulse I/O here."""
    if not user_id:
        return 401, {"error": "Not signed in."}
    cart = _own_cart(user_id, cart_id)
    if cart is None:
        return _not_found()
    if cart.get("status") not in ("linked", "sent"):
        return 409, {"error": "Link this cart to a FieldPulse customer first."}
    from fieldpulse_sync import cart_fill_problem
    problem = cart_fill_problem(cart)
    if problem:
        return 409, {"error": problem}
    view = _fill_view(cart)
    if view["busy"]:
        return 409, {"error": FILL_BUSY_NOTE}
    rec = cart.get("estimate_fill") if isinstance(cart.get("estimate_fill"), dict) else {}
    job, choices, expect = FILL_ROUTES.get(action), None, None
    if job is None:
        return _not_found()
    if action == "estimate":
        raw = body.get("estimate_id") if isinstance(body, dict) else None
        ids = {c.get("id") for c in view["candidates"]}
        if isinstance(raw, str) and raw.strip().isdigit():
            raw = int(raw.strip())
        if not view["can_choose"] or isinstance(raw, bool) or not isinstance(raw, int) \
                or raw not in ids:
            return 400, {"error": "Pick one of this customer's estimates."}
        jobs.set_cart_fill_pending(user_id, cart_id, rec.get("pending"), chosen_estimate_id=raw)
    elif action == "apply":
        if not view["can_apply"]:
            return 409, {"error": "Nothing to apply. Press Check again first."}
        # F-124: the Apply is bound to the preview + estimate on the user's screen; the
        # worker checks the same pair again under its leases before any write.
        expect = {"preview_id": _body_str(body, "preview_id"),
                  "estimate_id": _body_int(body, "estimate_id")}
        if expect["preview_id"] != view["preview_id"] or \
                expect["estimate_id"] != (view["estimate"] or {}).get("id"):
            return 409, {"error": FILL_REVIEW_NOTE}
        choices, err = _choices(body, view["plan"])
        if err:
            return 400, {"error": err}
    elif action == "undo":
        if not view["can_undo"]:
            return 409, {"error": "Nothing to undo."}
        expect = {"estimate_id": _body_int(body, "estimate_id"),
                  "snapshot_id": _body_int(body, "snapshot_id")}
        applied = view["applied"] or {}
        if expect["estimate_id"] != applied.get("estimate_id") or \
                expect["snapshot_id"] != applied.get("snapshot_id"):
            return 409, {"error": FILL_REVIEW_NOTE}
    if not _queue_fill(user_id, cart_id, job, choices, expect):
        return 503, {"error": "Couldn't queue it right now. Try again shortly."}
    return 202, {"status": "queued", "id": cart_id, "action": job}


def request_send(user_id, cart_id):
    """POST /carts/<id>/send (E4's Send, retired): an alias of "Check again" (E6 plan). An
    old app version pressing Send gets a fresh preview, never a write."""
    return request_fill(user_id, cart_id, "plan")
