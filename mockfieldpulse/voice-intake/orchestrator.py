"""Flask orchestrator that ties the extractor and writer together.

Exposes an HTTP endpoint that takes a call transcript, runs it through
extract_intake() (Claude), then write_intake_to_fieldpulse() (mock FieldPulse),
and returns the combined result. Intended to be reached by an iPhone Shortcut
(via ngrok) that POSTs transcripts. Audio→text happens elsewhere.
"""

import functools
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from clerk_backend_api import AuthenticateRequestOptions, Clerk
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from psycopg_pool import PoolTimeout

import admin_panel
import auth
import carts_panel
import documents_panel
import jobs
import ratelimit
from consultation_writer import WriterError as ConsultWriterError
from customer_source import CustomerSourceError, list_customers
from extractor import ExtractionError, extract_intake
from fieldpulse_writer import WriterError, write_intake_to_fieldpulse
from jobs import TRANSCRIPT_ONLY, create_job, get_job, list_recent_jobs
from observability import init_sentry, report
from pipeline import run_from_transcript as _run_consult_from_transcript
from queue_setup import enqueue_consultation
from storage import (
    StorageError,
    check_upload,
    generate_consultation_key,
    generate_upload_url,
)
from transcriber import TranscriptionError, transcribe_audio

_HERE = Path(__file__).resolve().parent
load_dotenv(_HERE / ".env")

# Sentry (errors + tracing). No-op unless SENTRY_DSN is set. Before the Flask
# app exists so the Flask integration covers every request.
init_sentry("orchestrator")

# Render sets $PORT; default to 5100 for local dev so existing scripts /
# curl commands keep working. (Under gunicorn on Render, gunicorn binds
# via --bind 0.0.0.0:$PORT and this app.run() never executes.)
PORT = int(os.environ.get("PORT", 5100))

# --- Clerk auth ------------------------------------------------------------
#
# Verifies incoming session tokens against Clerk before any protected route
# runs. Networkless once Clerk's JWKS is cached — one round-trip on first
# request, then all subsequent verifies are local RSA checks.
#
# Endpoints that must have this on:
#   /consultation/upload-url, /consultation/submit, /job-status/<id>,
#   /jobs/recent, /app/customers (GET only), /process-consultation,
#   /admin/* (admin panel: every signed-in user may read; Delete and Send are
#   admin-only, see auth.py / @auth.admin_only).
# Public: /health, and /inbound/cart (own shared secret, see _PUBLIC_PATHS).
#
# We used to require x-intake-key on every request. That's retired here —
# Clerk sessions are the real gate now.
_CLERK_SECRET = os.environ.get("CLERK_SECRET_KEY")
if not _CLERK_SECRET:
    # Loud failure at boot: an unprotected orchestrator is worse than one
    # that won't start. Local dev must set CLERK_SECRET_KEY in .env.
    raise RuntimeError(
        "CLERK_SECRET_KEY is not set. Add it to voice-intake/.env "
        "(Clerk dashboard → API Keys → 'Secret key' — starts with sk_test_ or sk_live_)."
    )
_clerk_sdk = Clerk(bearer_auth=_CLERK_SECRET)

# Origins Clerk should accept tokens from — used to defend against a token
# issued for a different app being replayed here. Comma-separated env var
# lets ops list every host the app runs on (localhost:5173 for dev; the
# deployed app URL in prod).
_AUTHORIZED_PARTIES = [
    p.strip() for p in os.environ.get(
        "CLERK_AUTHORIZED_PARTIES",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if p.strip()
]

# --- Logging ----------------------------------------------------------------

logger = logging.getLogger("voice_intake.orchestrator")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

app = Flask(__name__)

# CORS (S2) + admin-only routes (S1) live in auth.py: CORS_ALLOWED_ORIGINS set ->
# exactly those browser origins, unset -> "*" with a startup warning; ADMIN_USER_IDS
# unset -> a startup warning and every @auth.admin_only route answers 403.
auth.init_app(app)
# S3: client IP from exactly one proxy hop (Render) for the per-IP limits; the limits
# themselves are the @ratelimit.limit(...) lines on the writing routes below.
ratelimit.init_app(app)


# --- A realistic baked-in sample for /test-with-sample ----------------------

SAMPLE_TRANSCRIPT = """\
REP: Hi, this is Mike with 3 Day Kitchen and Bath, returning your call. Is now an okay time?
PROSPECT: Yeah, now's good. Thanks for getting back to me.
REP: Of course. So tell me a little about what you're thinking of doing.
PROSPECT: We want to redo our kitchen. It's the original from when we bought the place and it's just really dated.
REP: A full kitchen remodel, got it. And I didn't catch your name?
PROSPECT: It's Greg Halloran.
REP: Greg, great. What part of town are you in?
PROSPECT: We're over on the west side, near Lincoln Elementary.
REP: And do you know when the home was built?
PROSPECT: I want to say early 2000s. 2003 maybe?
REP: Okay. How long have you all lived there?
PROSPECT: About six years now.
REP: Are you planning to move, or is this a stay-put project?
PROSPECT: Oh no, we're staying put. We love the neighborhood.
REP: Do you have any products picked out yet, or any plans drawn up?
PROSPECT: Not really. My wife's been pinning stuff but nothing decided. No drawings or anything.
REP: Got it. Any time frame in mind?
PROSPECT: We'd like to get going this fall if we can.
REP: And how'd you hear about us?
PROSPECT: You guys did my coworker's bathroom, Dana Pruitt. She passed along your number.
REP: Love a referral. Now are you married? What's your wife's name?
PROSPECT: Yep, my wife is Sandra.
REP: Perfect. There's no cost for the consultation, but I'd want both of you there. Does sometime next week work?
PROSPECT: Probably, yeah. Let me check with Sandra and get back to you on the exact day.
REP: Sounds good. Can I grab your address and an email for the pre-meeting info?
PROSPECT: Sure. 1714 Brookhaven Drive. And email is greg.halloran at gmail dot com.
REP: Got it. I'll send that over today.
"""


# --- Baked-in consultation sample for /test-consultation-sample ------------

SAMPLE_CONSULTATION_TRANSCRIPT = """\
REP: Thanks for having me in. Walk me through what you're imagining for the kitchen.
HOMEOWNER: We've been here twelve years. Kitchen is original from '92 — really tired. We want to open up the half-wall between the kitchen and the dining room.
REP: A structural change, got it. Plumbing — keeping the sink where it is?
HOMEOWNER: Sink stays, no real plumbing moves planned.
REP: Electrical changes? Any panel concerns?
HOMEOWNER: A few new outlets along the new island. The panel's about ten years old, so we're fine there.
REP: Lighting?
HOMEOWNER: Recessed over the island, plus under-cabinet LEDs.
REP: Appliances — what's staying, what's new?
HOMEOWNER: Keep the fridge for now. New gas range, new dishwasher, and a drawer microwave under the island.
REP: Hood?
HOMEOWNER: New vented hood, ducted to the outside.
REP: Style and feeling for the space?
HOMEOWNER: Bright and open. White shaker cabinets, quartz counters, brushed nickel hardware.
REP: Budget range you're comfortable with?
HOMEOWNER: We're thinking 45 to 55 thousand, hoping closer to 45.
REP: Time frame in mind?
HOMEOWNER: We'd love to start in September and have it usable by Thanksgiving. We've been talking about it for over a year.
REP: Any plans drawn or products picked out already?
HOMEOWNER: No, just Pinterest boards and a couple of showroom visits.
REP: Chances you actually move forward — 50, 75 percent?
HOMEOWNER: Honestly, 85 percent. We're ready.
REP: I want to walk you through our process before we wrap up — the UFC presentation.
HOMEOWNER: Sure.
REP: If I come back with a plan you like that's reasonably on budget, how would you score that on a 1 to 10?
HOMEOWNER: I'd say a nine. If the design works, we're going.
REP: Anything you're worried about?
HOMEOWNER: Mostly the timeline around the holidays. I don't want to be eating off paper plates in November.
REP: Any financing — or could you do this if you wanted to?
HOMEOWNER: No financing, we'd pay out of pocket.
REP: I'd like to come back next Thursday at six to walk you through the design.
HOMEOWNER: That works. Thursday at six.
"""


# --- Auth -------------------------------------------------------------------

# Routes that do NOT require a Clerk session token. Everything else must have
# a valid Bearer token on the Authorization header. Keep this list tight —
# add here only if a caller genuinely can't send a token (health checks,
# public probes). All new app-facing endpoints should stay off this list.
# /inbound/cart: called by our Cloudflare Email Worker (E5), not the app; it is
# guarded by its own shared secret (X-Inbound-Secret, carts_panel.receive_inbound).
_PUBLIC_PATHS = frozenset(["/health", "/inbound/cart"])


@app.before_request
def _require_clerk_session():
    """Verify the Clerk session token on every non-public request.

    Flow:
      1. Skip OPTIONS (CORS preflights don't carry auth headers and are
         answered by Flask-CORS with the right Access-Control-Allow-* set).
      2. Skip anything in _PUBLIC_PATHS (currently just /health).
      3. Call Clerk's authenticate_request against the incoming request.
         Networkless after the first JWKS fetch.
      4. On not-signed-in, return 401 with a JSON error body.
      5. On success, stash the Clerk user id on flask.g in case a route
         wants to attribute writes to a specific user (Chunk C will use
         this for org-scoping).
      6. S9: a signed-in user not on ALLOWED_USER_IDS (+ ADMIN_USER_IDS) → 403
         {"error": "not_allowed"} (auth.refuse_unlisted; list unset = everyone).
    """
    if request.method == "OPTIONS" or request.path in _PUBLIC_PATHS:
        return
    try:
        state = _clerk_sdk.authenticate_request(
            request,
            AuthenticateRequestOptions(authorized_parties=_AUTHORIZED_PARTIES),
        )
    except Exception as exc:  # noqa: BLE001 — never want SDK bugs to 500 auth
        logger.warning("Clerk auth threw on %s: %s", request.path, exc)
        report(exc, "Clerk authenticate_request raised",
               route=request.url_rule.rule if request.url_rule else "/unmatched")
        return jsonify({
            "status": "unauthorized",
            "error": "Session verification failed.",
        }), 401
    if not state.is_signed_in:
        reason = state.message or "Not signed in."
        logger.info("Rejected request to %s: %s", request.path, reason)
        return jsonify({
            "status": "unauthorized",
            "error": reason,
        }), 401
    # Stash for later routes / logging. Clerk session tokens put the user id
    # in the 'sub' claim.
    from flask import g
    payload = state.payload or {}
    g.clerk_user_id = payload.get("sub")
    g.clerk_session_id = payload.get("sid")
    # S9: only users on ALLOWED_USER_IDS (+ admins) get past here; unset = everyone.
    return auth.refuse_unlisted(g.clerk_user_id)


# --- Core pipeline ----------------------------------------------------------

def _run_pipeline(transcript, source):
    """Run extract -> write. Returns (response_dict, http_status_code).

    Handles the two expected failure modes (extraction, writer). Unexpected
    exceptions are allowed to propagate to the route's catch-all (500).
    """
    start = time.monotonic()
    logger.info(
        "Request received (source=%s, transcript_len=%d chars)",
        source or "—", len(transcript),
    )

    # --- Extraction (Claude) ---
    try:
        extraction = extract_intake(transcript)
    except ExtractionError as exc:
        elapsed = round(time.monotonic() - start, 1)
        logger.warning("Extraction failed after %.1fs: %s", elapsed, exc)
        return {
            "status": "extraction_failed",
            "error": str(exc),
            "elapsed_seconds": elapsed,
        }, 422

    # --- Write (mock FieldPulse) ---
    try:
        fieldpulse = write_intake_to_fieldpulse(extraction, transcript)
    except WriterError as exc:
        elapsed = round(time.monotonic() - start, 1)
        logger.error("Writer failed after %.1fs: %s", elapsed, exc)
        return {
            "status": "writer_failed",
            "error": str(exc),
            "extraction": extraction,  # surface what Claude figured out
            "elapsed_seconds": elapsed,
        }, 502

    elapsed = round(time.monotonic() - start, 1)
    logger.info(
        "Success in %.1fs: customer=%s job=%s",
        elapsed, fieldpulse.get("customer_id"), fieldpulse.get("job_id"),
    )
    return {
        "status": "success",
        "extraction": extraction,
        "fieldpulse": fieldpulse,
        "elapsed_seconds": elapsed,
    }, 200


def _handle(transcript, source):
    """Route wrapper: run the pipeline, converting anything unexpected to 500."""
    try:
        result, code = _run_pipeline(transcript, source)
    except Exception as exc:  # noqa: BLE001 — deliberate catch-all for 500
        logger.exception("Unexpected error during pipeline")
        return jsonify({
            "status": "error",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }), 500
    return jsonify(result), code


# --- Endpoints --------------------------------------------------------------

@app.get("/health")
def health():
    """Public (no Clerk). Checks the database through the pool (SELECT 1,
    answers within ~5 s whatever hangs; jobs.db_ping), so a stuck pool turns
    into 503 and Render's health check can restart the service. A failure also
    feeds the pool self-repair (jobs.note_pool_timeout). Fixed bodies only."""
    if jobs.db_ping():
        return jsonify({"status": "ok", "service": "voice-intake-orchestrator"})
    return jsonify({"status": "unavailable", "service": "voice-intake-orchestrator",
                    "error": "Database unavailable"}), 503


@app.errorhandler(PoolTimeout)
def _db_pool_timeout(exc):
    """Any route that could not get a DB connection (F-82). Counts toward the
    pool self-repair, logs the pool counters (inside jobs), reports to Sentry
    with numeric counters as tags (the Flask integration would not see a
    handled error), and answers the JSON shape the app already shows."""
    info = jobs.note_pool_timeout()
    report(exc, "Database pool timeout",
           route=request.url_rule.rule if request.url_rule else "/unmatched",
           pool_replaced=info["pool_replaced"], **info["stats"])
    return jsonify({"status": "db_unavailable",
                    "error": "The database is not responding. Try again in a minute."}), 503


@app.post("/process-transcript")
@auth.admin_only
def process_transcript():
    body = request.get_json(silent=True) or {}
    transcript = body.get("transcript")
    source = body.get("source")
    if not isinstance(transcript, str) or not transcript.strip():
        return jsonify({
            "status": "bad_request",
            "error": "Request body must include a non-empty 'transcript' string",
        }), 400
    return _handle(transcript, source)


@app.post("/test-with-sample")
@auth.admin_only
def test_with_sample():
    return _handle(SAMPLE_TRANSCRIPT, "test-with-sample")


# --- Consultation pipeline --------------------------------------------------

def _run_consultation_pipeline(transcript, customer_id, source, transcription_seconds=None):
    """Extract -> write consultation. Returns (response_dict, http_status_code).

    DEPRECATED sync path only (the live async flow is worker.py +
    fieldpulse_sync). Delegates to pipeline.run_from_transcript (mock writer)
    and maps stage-specific exceptions to HTTP status codes.
    """
    start = time.monotonic()
    logger.info(
        "Consultation request received (source=%s, transcript_len=%d chars, customer_id=%s)",
        source or "—", len(transcript), customer_id or "—",
    )

    try:
        result = _run_consult_from_transcript(
            transcript, customer_id=customer_id, source=source,
        )
    except ExtractionError as exc:
        elapsed = round(time.monotonic() - start, 1)
        logger.warning("Consultation extraction failed after %.1fs: %s", elapsed, exc)
        return {
            "status": "extraction_failed",
            "error": str(exc),
            "elapsed_seconds": elapsed,
        }, 422
    except ConsultWriterError as exc:
        elapsed = round(time.monotonic() - start, 1)
        logger.error("Consultation writer failed after %.1fs: %s", elapsed, exc)
        # pipeline attaches the completed extraction to the WriterError so
        # we can still show Claude's output when the FieldPulse write fails.
        return {
            "status": "writer_failed",
            "error": str(exc),
            "extraction": getattr(exc, "extraction", None),
            "elapsed_seconds": elapsed,
        }, 502

    elapsed = round(time.monotonic() - start, 1)
    response = {
        "status": "success",
        "transcript": result["transcript"],
        "extraction": result["extraction"],
        "fieldpulse": result["fieldpulse"],
        "elapsed_seconds": elapsed,
    }
    if transcription_seconds is not None:
        response["transcription_seconds"] = transcription_seconds
    return response, 200


def _handle_consultation(transcript, customer_id, source, transcription_seconds=None):
    """Route wrapper for consultation calls — wraps unexpected exceptions as 500."""
    try:
        result, code = _run_consultation_pipeline(
            transcript, customer_id, source, transcription_seconds
        )
    except Exception as exc:  # noqa: BLE001 — deliberate catch-all for 500
        logger.exception("Unexpected error during consultation pipeline")
        return jsonify({
            "status": "error",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }), 500
    return jsonify(result), code


@app.post("/process-consultation")
@auth.admin_only
def process_consultation():
    """DEPRECATED — synchronous consultation endpoint. The app no longer
    calls it (paste now goes through /consultation/submit with a
    `transcript`). Kept server-side until stage 6; it still writes to the
    MOCK FieldPulse via pipeline.run_from_transcript, never to real FieldPulse.

    End-to-end consultation: audio file -> transcribe -> extract -> write.

    Accepts EITHER:
      - multipart/form-data with field `audio` (audio file) and optional
        form fields `customer_id`, `source`. Transcribes via Deepgram.
      - JSON body {"transcript": "...", "customer_id": "...", "source": "..."}.
        Skips transcription and uses the transcript directly.
    """
    transcript = None
    customer_id = None
    source = None
    transcription_seconds = None

    content_type = request.content_type or ""
    if content_type.startswith("multipart/form-data"):
        audio = request.files.get("audio")
        if not audio or not audio.filename:
            return jsonify({
                "status": "bad_request",
                "error": "multipart request must include 'audio' file",
            }), 400
        customer_id, customer_id_error = _parse_customer_id(request.form.get("customer_id"))
        if customer_id_error:
            return jsonify({"status": "bad_request", "error": customer_id_error}), 400
        source = (request.form.get("source") or "").strip() or None

        # Save to temp, transcribe, then clean up — guaranteed via try/finally.
        suffix = os.path.splitext(audio.filename)[1] or ".wav"
        fd, tmp_path = tempfile.mkstemp(prefix="consult_", suffix=suffix)
        os.close(fd)
        try:
            audio.save(tmp_path)
            t_start = time.monotonic()
            logger.info(
                "Consultation transcription started (file=%s, customer_id=%s)",
                audio.filename, customer_id or "—",
            )
            try:
                tr = transcribe_audio(tmp_path)
            except TranscriptionError as exc:
                t_elapsed = round(time.monotonic() - t_start, 1)
                logger.warning(
                    "Consultation transcription failed after %.1fs: %s", t_elapsed, exc
                )
                return jsonify({
                    "status": "transcription_failed",
                    "error": str(exc),
                    "elapsed_seconds": t_elapsed,
                }), 422
            transcript = tr.get("transcript") or ""
            transcription_seconds = round(time.monotonic() - t_start, 1)
            logger.info(
                "Consultation transcription done (%.1fs, audio %.1fs, %d chars)",
                transcription_seconds,
                float(tr.get("duration_seconds") or 0.0),
                len(transcript),
            )
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        if not transcript.strip():
            return jsonify({
                "status": "transcription_failed",
                "error": "Transcription returned an empty transcript",
            }), 422

    else:
        body = request.get_json(silent=True) or {}
        transcript = body.get("transcript")
        customer_id, customer_id_error = _parse_customer_id(body.get("customer_id"))
        if customer_id_error:
            return jsonify({"status": "bad_request", "error": customer_id_error}), 400
        source = body.get("source")
        if not isinstance(transcript, str) or not transcript.strip():
            return jsonify({
                "status": "bad_request",
                "error": (
                    "Send either multipart/form-data with an 'audio' file, "
                    "or JSON with a non-empty 'transcript' string."
                ),
            }), 400

    return _handle_consultation(transcript, customer_id, source, transcription_seconds)


@app.post("/test-consultation-sample")
@auth.admin_only
def test_consultation_sample():
    """Smoke-test the consultation extract+write wiring with a baked-in transcript."""
    return _handle_consultation(
        SAMPLE_CONSULTATION_TRANSCRIPT, customer_id=None, source="test-consultation-sample"
    )


# --- Async consultation flow (direct-to-R2 upload) -------------------------
# Replaces /process-consultation. The app calls these in order (paste skips 1-2
# and sends {"transcript"} to submit):
#   1. POST /consultation/upload-url   -> get a presigned R2 PUT URL + audio_key
#   2. (browser PUTs the audio directly to R2 — bypasses the orchestrator)
#   3. POST /consultation/submit       -> creates the job + enqueues; returns
#                                         job_id and HTTP 202
#   4. GET  /job-status/<job_id>       -> polled until status=='done'|'failed'

# S4: the audio Content-Types we sign into an upload URL (compared without codec
# params, lower case). The app's recorder makes audio/webm (Chrome/Android), audio/mp4
# (Safari/iPhone) or audio/ogg (Firefox); the file picker reports what the OS says
# (iPhone Voice Memos .m4a = audio/x-m4a or audio/mp4, .mp3 = audio/mpeg, ...).
# `video/webm`: browsers often label audio-only WebM files that way.
AUDIO_CONTENT_TYPES = frozenset({
    "audio/webm", "audio/ogg", "audio/opus",
    "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/aac", "audio/x-aac", "audio/aacp",
    "audio/mpeg", "audio/mp3", "audio/x-mp3", "audio/mpeg3",
    "audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave",
    "audio/flac", "audio/x-flac", "audio/3gpp", "audio/3gpp2", "audio/amr", "audio/x-caf",
    "video/webm",
})
# S4: a 2-hour recording at the browser's default ~128 kbit/s is ~115 MB; 500 MB leaves
# room for higher-bitrate files (a 2-hour 16-bit mono 16 kHz WAV is ~230 MB).
MAX_AUDIO_BYTES = 500 * 1024 * 1024
# Mock ids look like "cust_ab12cd34"; real FieldPulse ids are integers (they
# reach us as JSON numbers from the picker, or as digit strings).
_CUSTOMER_ID_RE = re.compile(r"^(cust_[A-Za-z0-9]+|[0-9]{1,20})$")


def _parse_customer_id(raw):
    """(customer_id_str_or_None, error_message_or_None). Accepts a mock
    "cust_..." id, a real integer id, or nothing. Stored as TEXT."""
    if raw is None or raw == "":
        return None, None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None, "customer_id must be a string or an integer"
    value = str(raw).strip()
    if not value:
        return None, None
    if not _CUSTOMER_ID_RE.match(value):
        return None, (
            f"customer_id '{value[:40]}' has invalid format "
            f"(expected cust_... or a numeric FieldPulse id)"
        )
    return value, None


_IDENTITY_FIELDS = ("display_name", "first_name", "last_name", "phone", "email",
                    "company_name", "address")   # display only (admin header)


def _identity_text(v):
    """str (trimmed, max 200 chars) or None. Numbers -> str; anything else -> None."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        v = str(v)
    if not isinstance(v, str):
        return None
    v = v.strip()[:200]
    return v or None


def _parse_customer_identity(raw, customer_id):
    """(identity_dict_or_None, error_message_or_None). The picker's selected
    customer, stored on the job so the worker can create/link a mock customer
    for a real FieldPulse id without guessing by name. Its id must be the
    same customer_id the request sends.

    UNVERIFIED client input (review-log F-24): the id check is a consistency
    check, not authentication of the names/phone/email. Any signed-in user
    can submit any fields for an id. Acceptable mid-trial (only Clerk-signed-in
    Mike/Nischal, and it only shapes the MOCK customer the writer creates).
    Deferred: server-verified identity and a link-correction path, required
    before multi-tenant or before writing to real FieldPulse."""
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "customer must be an object"
    ident_id, err = _parse_customer_id(raw.get("id"))
    if err or ident_id is None or ident_id != customer_id:
        return None, "customer.id must match customer_id"
    identity = {"id": ident_id}
    identity.update({f: _identity_text(raw.get(f)) for f in _IDENTITY_FIELDS})
    return identity, None


_AUDIO_KEY_RE = re.compile(r"^consultations/[A-Za-z0-9\-]+\.[A-Za-z0-9]{1,10}$")
# Pasted transcripts (paste path of /consultation/submit). A 2-hour
# consultation is roughly 120-150k characters; 400k leaves headroom.
_MIN_TRANSCRIPT_CHARS = 20
_MAX_TRANSCRIPT_CHARS = 400_000


def _is_allowed_content_type(ct):
    if not isinstance(ct, str) or not ct:
        return False
    # Strip codec params, e.g. "audio/webm;codecs=opus" -> "audio/webm"
    base = ct.split(";", 1)[0].strip().lower()
    return base in AUDIO_CONTENT_TYPES


_TOO_BIG_AUDIO = "The recording is larger than 500 MB, so it can't be uploaded."


def _bad_request(message, code=400):
    return jsonify({"error": message}), code


@app.post("/consultation/upload-url")
@ratelimit.limit(ratelimit.UPLOAD)
def consultation_upload_url():
    """Step 1 of the async flow. Body:
        { "filename": "...", "content_type": "audio/...", "customer_id"?: "cust_..." | 12345,
          "size"?: <bytes> }   (optional; > 500 MB -> 413 before anything is uploaded)

    Returns { "upload_url", "audio_key" }. The app then PUTs the audio
    directly to `upload_url`, sending the SAME `Content-Type` header it
    passed here (the value is baked into the SigV4 signature; R2 will
    reject the PUT otherwise).
    """
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return _bad_request("Request body must be a JSON object")
    filename = (body.get("filename") or "").strip()
    content_type = (body.get("content_type") or "").strip()
    customer_id, customer_id_error = _parse_customer_id(body.get("customer_id"))

    if not filename:
        return _bad_request("'filename' is required")
    if not content_type:
        return _bad_request("'content_type' is required")
    if not _is_allowed_content_type(content_type):
        return _bad_request(
            f"That file type ({content_type[:60]}) can't be uploaded. Use an audio "
            f"recording such as .m4a, .mp3, .wav, .webm or .ogg."
        )
    size = body.get("size")
    if size is not None:
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            return _bad_request("'size' must be the file size in bytes")
        if size > MAX_AUDIO_BYTES:
            return _bad_request(_TOO_BIG_AUDIO, code=413)
    if customer_id_error:
        return _bad_request(customer_id_error)

    try:
        audio_key = generate_consultation_key(filename)
        upload_url = generate_upload_url(audio_key, content_type)
    except StorageError as exc:
        logger.error("Upload URL generation failed: %s", exc)
        report(exc, "R2 upload URL generation failed")
        return jsonify({"error": str(exc)}), 502

    logger.info(
        "Issued upload URL: audio_key=%s content_type=%s customer_id=%s",
        audio_key, content_type, customer_id or "—",
    )
    return jsonify({
        "upload_url": upload_url,
        "audio_key": audio_key,
    })


@app.post("/consultation/submit")
@ratelimit.limit(ratelimit.UPLOAD)
def consultation_submit():
    """Step 2 of the async flow. Body, with EXACTLY ONE input:
        { "audio_key": "consultations/..."      (recorded/uploaded audio in R2)
          | "transcript": "..."                  (pasted text; worker skips transcription),
          "customer_id"?: "...", "source"?: "...",
          "customer"?: {id, display_name, first_name, last_name, phone, email},
          "mode"?: "transcript_only" }   (Quick record: transcribe only, no AI
                                          extraction, no FieldPulse; audio only and
                                          no customer, else 400. Any other value or
                                          absent = a normal consultation.)

    Audio: verifies the R2 object exists (the client PUT succeeded), is not empty,
    has an allowed audio Content-Type and is <= 500 MB (S4; otherwise it is deleted
    and no job row is created). Then
    creates a consultation_jobs row, enqueues it for the worker, and returns
    { "job_id", "status": "queued" } with HTTP 202. No extraction or
    FieldPulse work happens here.
    """
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return _bad_request("Request body must be a JSON object")
    raw_key = body.get("audio_key")
    audio_key = raw_key.strip() if isinstance(raw_key, str) else ""
    raw_transcript = body.get("transcript")
    customer_id, customer_id_error = _parse_customer_id(body.get("customer_id"))
    raw_source = body.get("source")
    source = (raw_source.strip() if isinstance(raw_source, str) else "")[:64] or "3day-app"
    customer, customer_error = (None, None)
    if not customer_id_error:
        customer, customer_error = _parse_customer_identity(body.get("customer"), customer_id)

    transcript = None
    if raw_transcript is not None:
        if audio_key:
            return _bad_request("Send either 'audio_key' or 'transcript', not both")
        if not isinstance(raw_transcript, str) or not raw_transcript.strip():
            return _bad_request("'transcript' must be a non-empty string")
        transcript = raw_transcript.strip()
        if len(transcript) < _MIN_TRANSCRIPT_CHARS:
            return _bad_request(
                f"'transcript' is too short ({len(transcript)} characters; "
                f"need at least {_MIN_TRANSCRIPT_CHARS})"
            )
        if len(transcript) > _MAX_TRANSCRIPT_CHARS:
            return _bad_request(
                f"'transcript' is too long ({len(transcript):,} characters; "
                f"max {_MAX_TRANSCRIPT_CHARS:,}, about 4 hours of talk)",
                code=413,
            )
    elif not audio_key:
        return _bad_request("'audio_key' or 'transcript' is required")
    elif not _AUDIO_KEY_RE.match(audio_key):
        return _bad_request(
            f"audio_key '{audio_key[:80]}' has invalid format "
            f"(expected consultations/<uuid>.<ext>)"
        )
    if customer_id_error:
        return _bad_request(customer_id_error)
    if customer_error:
        return _bad_request(customer_error)
    mode = TRANSCRIPT_ONLY if body.get("mode") == TRANSCRIPT_ONLY else None
    if mode and transcript is not None:
        return _bad_request("Transcript only needs a recording, not pasted text.")
    if mode and (customer_id or body.get("customer") is not None):
        return _bad_request("Transcript only is for a recording without a customer.")
    if mode:
        # AI cost budget: a Quick record costs one plain-summary Claude call (normal
        # consultations keep only the UPLOAD limit above).
        limited = ratelimit.check_ai_summary()
        if limited is not None:
            return limited

    if audio_key:
        try:
            problem, _size = check_upload(audio_key, AUDIO_CONTENT_TYPES, MAX_AUDIO_BYTES)
        except StorageError as exc:
            logger.error("Failed to verify R2 key: %s", exc)
            report(exc, "R2 HEAD check on submit failed")
            return jsonify({"error": f"Could not verify R2 upload: {exc}"}), 502

        if problem == "missing":
            return _bad_request(
                f"audio_key '{audio_key}' does not exist in R2 — the upload may "
                f"have failed. Request a fresh upload URL and try again.",
                code=404,
            )
        if problem == "too_large":
            return _bad_request(_TOO_BIG_AUDIO, code=413)
        if problem == "empty":
            return _bad_request("The uploaded recording is empty. Record or choose it again.")
        if problem is not None:      # wrong_type (or anything unexpected)
            return _bad_request("The uploaded file is not an allowed audio type. "
                                "Upload the recording again.")

    job = create_job(
        audio_key=audio_key or None, transcript=transcript,
        customer_id=customer_id, source=source, customer=customer, mode=mode,
    )
    enqueue_consultation(job["id"])
    logger.info(
        "Enqueued consultation job %s (input=%s customer_id=%s source=%s mode=%s)",
        job["id"], "audio" if audio_key else f"paste {len(transcript)} chars",
        customer_id or "—", source, mode or "normal",
    )
    return jsonify({
        "job_id": job["id"],
        "status": job["status"],
    }), 202


@app.get("/jobs/recent")
def jobs_recent():
    """List recent consultation jobs newest-first for the app's history view.
    Optional ?limit= (default 20, hard-capped at 50)."""
    raw = request.args.get("limit", "20")
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        return _bad_request(f"'limit' must be an integer (got {raw!r})")
    limit = max(1, min(limit, 50))
    return jsonify({"jobs": list_recent_jobs(limit)})


@app.get("/job-status/<job_id>")
def consultation_job_status(job_id):
    """Poll a consultation job's status. Returns the current record; on
    done the `result` JSONB is included; on failed the `error` field is."""
    job = get_job(job_id)
    if job is None:
        return jsonify({"error": f"Job not found: {job_id}"}), 404

    response = {
        "job_id": job["id"],
        "status": job["status"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "transcript_only": job.get("mode") == TRANSCRIPT_ONLY,
        # Quick record name (AI suggestion or the user's rename); None = "Quick record".
        "title": job.get("title") if job.get("mode") == TRANSCRIPT_ONLY else None,
    }
    if job["status"] == "done" and job.get("result") is not None:
        response["result"] = job["result"]
    if job["status"] == "failed" and job.get("error"):
        response["error"] = job["error"]
    return jsonify(response)


# --- App-facing endpoints (read-only, used by the React app) ---------------

@app.get("/app/customers")
def app_customers():
    """Customer list for the app's picker, newest-added first.

    Read-only. customer_source.list_customers() reads real FieldPulse when
    FIELDPULSE_READ_* is set, otherwise the mock. Customers are created in
    FieldPulse, never by this app (there is no POST route).
    """
    try:
        customers = list_customers()
    except CustomerSourceError as exc:
        logger.error("/app/customers failed (%s): %s", exc.status, exc)
        report(exc, "Customer list failed", status=exc.status, http_status=exc.http_status)
        return jsonify({"status": exc.status, "error": str(exc)}), exc.http_status
    logger.info("/app/customers -> %d customers", len(customers))
    return jsonify({"customers": customers})


# --- Who am I (S1) -------------------------------------------------------------
# The app hides/disables Delete and Send for non-admins. Only the flag, nothing else
# (no ids, no list of admins). The admin routes enforce it themselves.

@app.get("/me")
def me():
    return jsonify({"is_admin": auth.current_user_is_admin()})


# --- Admin panel (stage 3) ---------------------------------------------------
#
# Thin routes over admin_panel.py; protected by _require_clerk_session like
# everything else. Reads only our Postgres; the send action only enqueues;
# delete removes the consultation from OUR Postgres (+ R2 audio), never FieldPulse.

@app.get("/admin/consultations")
def admin_consultations():
    a = request.args
    code, body = admin_panel.list_consultations(
        search=a.get("q", ""), fp_filter=a.get("fp", ""),
        offset=a.get("offset", 0), limit=a.get("limit", admin_panel.DEFAULT_PAGE))
    return jsonify(body), code


@app.get("/admin/consultations/<job_id>")
def admin_consultation_detail(job_id):
    code, body = admin_panel.consultation_detail(job_id)
    return jsonify(body), code


@app.get("/admin/consultations/<job_id>/audio-url")
def admin_consultation_audio(job_id):
    code, body = admin_panel.audio_url(job_id)
    return jsonify(body), code


@app.post("/admin/consultations/<job_id>/send")
@ratelimit.limit(ratelimit.FIELDPULSE)
@auth.admin_only
def admin_consultation_send(job_id):
    from flask import g
    body = request.get_json(silent=True) or {}
    name = body.get("requested_by") if isinstance(body, dict) else None
    code, out = admin_panel.request_manual_send(
        job_id, user_id=getattr(g, "clerk_user_id", None), user_name=name)
    return jsonify(out), code


@app.post("/admin/consultations/<job_id>/reprocess")
@ratelimit.limit(ratelimit.UPLOAD)
@auth.admin_only
def admin_consultation_reprocess(job_id):
    """F-206 "Process again" for a FAILED consultation: re-queue only (409 unless
    failed; 202). The worker reuses a saved transcript, else re-runs the recording."""
    if admin_panel.reprocess_makes_summary(job_id):
        # A Quick record: Process again / Make summary again costs a summary call.
        limited = ratelimit.check_ai_summary()
        if limited is not None:
            return limited
    code, out = admin_panel.request_reprocess(job_id)
    return jsonify(out), code


@app.post("/admin/consultations/<job_id>/title")
@ratelimit.limit(ratelimit.RENAME)
def admin_consultation_title(job_id):
    """Rename a Quick record: {title} (trimmed, control characters removed, 1-80
    characters). Any signed-in user; quick records only (else 409)."""
    body = request.get_json(silent=True)
    raw = body.get("title") if isinstance(body, dict) else None
    code, out = admin_panel.rename_consultation(job_id, raw)
    return jsonify(out), code


@app.delete("/admin/consultations/<job_id>")
@ratelimit.limit(ratelimit.DELETE)
@auth.admin_only
def admin_consultation_delete(job_id):
    from flask import g
    code, out = admin_panel.delete_consultation(
        job_id, user_id=getattr(g, "clerk_user_id", None))
    return jsonify(out), code


# --- Vendor documents (stage P1b) ---------------------------------------------
#
# Thin routes over documents_panel.py; Clerk-protected like everything else.
# Upload goes browser -> R2 directly; the PDF is read by the RQ worker; no
# FieldPulse call of any kind.

def _json_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


@app.post("/documents/upload-url")
@ratelimit.limit(ratelimit.UPLOAD)
def documents_upload_url():
    body = _json_body()
    code, out = documents_panel.upload_url(body.get("filename"), body.get("size"))
    return jsonify(out), code


@app.post("/documents/submit")
@ratelimit.limit(ratelimit.UPLOAD)
def documents_submit():
    body = _json_body()
    raw = body.get("customer")
    if not isinstance(raw, dict):
        return _bad_request("'customer' is required (pick the customer first)")
    customer_id, err = _parse_customer_id(raw.get("id"))
    if err or customer_id is None:
        return _bad_request(err or "'customer.id' is required")
    customer, err = _parse_customer_identity(raw, customer_id)
    if err:
        return _bad_request(err)
    code, out = documents_panel.submit(body.get("file_key"), body.get("filename"),
                                       customer_id, customer)
    return jsonify(out), code


@app.get("/documents")
def documents_list():
    a = request.args
    customer_id, err = _parse_customer_id(a.get("customer_id"))
    if err:
        return _bad_request(err)
    code, out = documents_panel.list_documents(
        customer_id=customer_id, offset=a.get("offset", 0),
        limit=a.get("limit", documents_panel.DEFAULT_PAGE))
    return jsonify(out), code


# Per customer (stage P2). Static "customers" wins over /documents/<doc_id>.
def _route_customer_id(raw):
    customer_id, err = _parse_customer_id(raw)
    if err or customer_id is None:
        return None, _bad_request(err or "customer id is required")
    return customer_id, None


@app.get("/documents/customers")
def documents_customers():
    code, out = documents_panel.list_customers()
    return jsonify(out), code


@app.get("/documents/customers/<customer_id>")
def documents_customer(customer_id):
    cid, bad = _route_customer_id(customer_id)
    if bad:
        return bad
    code, out = documents_panel.customer_detail(cid)
    return jsonify(out), code


@app.post("/documents/customers/<customer_id>/send")
@ratelimit.limit(ratelimit.FIELDPULSE)
@auth.admin_only
def documents_customer_send(customer_id):
    from flask import g
    cid, bad = _route_customer_id(customer_id)
    if bad:
        return bad
    code, out = documents_panel.request_send(cid, user_id=getattr(g, "clerk_user_id", None))
    return jsonify(out), code


# Stage O3: the fill lives on the customer page. Check again / pick an estimate: any signed-in
# user; Apply / Undo: ADMIN. ✕ / Put back an item: any signed-in user (like upload).
@app.post("/documents/customers/<customer_id>/fill")
@ratelimit.limit(ratelimit.FIELDPULSE)
def documents_customer_fill_plan(customer_id):
    cid, bad = _route_customer_id(customer_id)
    if bad:
        return bad
    code, out = documents_panel.request_customer_fill(cid, "plan")
    return jsonify(out), code


@app.post("/documents/customers/<customer_id>/fill/estimate")
@ratelimit.limit(ratelimit.FIELDPULSE)
def documents_customer_fill_estimate(customer_id):
    cid, bad = _route_customer_id(customer_id)
    if bad:
        return bad
    code, out = documents_panel.request_customer_fill(cid, "estimate", request.get_json(silent=True))
    return jsonify(out), code


@app.post("/documents/customers/<customer_id>/fill/<action>")
@ratelimit.limit(ratelimit.FIELDPULSE)
@auth.admin_only
def documents_customer_fill_write(customer_id, action):
    if action not in ("apply", "undo"):
        return jsonify({"error": "Not found."}), 404
    cid, bad = _route_customer_id(customer_id)
    if bad:
        return bad
    code, out = documents_panel.request_customer_fill(cid, action, request.get_json(silent=True))
    return jsonify(out), code


@app.post("/documents/customers/<customer_id>/items/<action>")
@ratelimit.limit(ratelimit.FIELDPULSE)
def documents_customer_item(customer_id, action):
    if action not in ("remove", "restore"):
        return jsonify({"error": "Not found."}), 404
    cid, bad = _route_customer_id(customer_id)
    if bad:
        return bad
    code, out = documents_panel.set_item_removed(cid, request.get_json(silent=True),
                                                 action == "remove")
    return jsonify(out), code


@app.get("/documents/<doc_id>")
def documents_detail(doc_id):
    code, out = documents_panel.document_detail(doc_id)
    return jsonify(out), code


# Stage O2: an Onyx order preview fills the customer's EXISTING estimate (the worker does
# every FieldPulse call). Check again / pick an estimate: any signed-in user (read-only
# preview). Apply / Undo write to Mike's real estimate: ADMIN only (S1).
@app.post("/documents/<doc_id>/fill")
@ratelimit.limit(ratelimit.FIELDPULSE)
def documents_fill_plan(doc_id):
    code, out = documents_panel.request_fill(doc_id, "plan")
    return jsonify(out), code


@app.post("/documents/<doc_id>/fill/estimate")
@ratelimit.limit(ratelimit.FIELDPULSE)
def documents_fill_estimate(doc_id):
    code, out = documents_panel.request_fill(doc_id, "estimate", request.get_json(silent=True))
    return jsonify(out), code


@app.post("/documents/<doc_id>/fill/<action>")
@ratelimit.limit(ratelimit.FIELDPULSE)
@auth.admin_only
def documents_fill_write(doc_id, action):
    if action not in ("apply", "undo"):
        return jsonify({"error": "Not found."}), 404
    code, out = documents_panel.request_fill(doc_id, action, request.get_json(silent=True))
    return jsonify(out), code


@app.delete("/documents/<doc_id>")
@ratelimit.limit(ratelimit.DELETE)
@auth.admin_only
def documents_delete(doc_id):
    from flask import g
    code, out = documents_panel.delete_document(
        doc_id, user_id=getattr(g, "clerk_user_id", None))
    return jsonify(out), code


# --- Ferguson carts (stage E2) ------------------------------------------------
#
# Thin routes over carts_panel.py. /inbound/cart is public (shared secret, our
# Cloudflare Email Worker only); /carts* are Clerk-protected and always scoped to
# the signed-in user's own carts. No FieldPulse write (E3 reads the customer list).

def _user_id():
    from flask import g
    return getattr(g, "clerk_user_id", None)


def _inbound_guard(view):
    """F-120: the webhook's config/secret check runs BEFORE the rate limiter, so an
    unset config stays 503 and a wrong secret stays 401 whatever the counter says, and
    only requests with the right secret ever reach (and use up) the budget."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        refused = carts_panel.inbound_guard(request.headers.get("X-Inbound-Secret"))
        if refused:
            return jsonify(refused[1]), refused[0]
        return view(*args, **kwargs)
    return wrapper


@app.post("/inbound/cart")
@_inbound_guard
# S3: per IP (the Email Worker's Cloudflare egress), checked after the secret, before
# the body is read or stored.
@ratelimit.limit(ratelimit.INBOUND, by="ip")
def inbound_cart():
    code, out = carts_panel.receive_inbound(
        request.headers.get("X-Inbound-Secret"), request.content_length,
        lambda: request.get_data(cache=False))
    return jsonify(out), code


@app.get("/carts/address")
def carts_address():
    code, out = carts_panel.cart_address(_user_id())
    return jsonify(out), code


@app.get("/carts")
def carts_list():
    a = request.args
    code, out = carts_panel.list_carts(_user_id(), offset=a.get("offset", 0),
                                       limit=a.get("limit", carts_panel.DEFAULT_PAGE))
    return jsonify(out), code


@app.get("/carts/<cart_id>")
def carts_detail(cart_id):
    code, out = carts_panel.cart_detail(_user_id(), cart_id)
    return jsonify(out), code


@app.delete("/carts/<cart_id>")
@ratelimit.limit(ratelimit.DELETE)
def carts_delete(cart_id):
    code, out = carts_panel.delete_cart(_user_id(), cart_id)
    return jsonify(out), code


# Stage E3: link a cart to a FieldPulse customer. /match only queues the worker
# auto-match; /customer checks the id with the read-only customer list (bounded,
# like /app/customers). Neither writes to FieldPulse.
@app.post("/carts/<cart_id>/match")
@ratelimit.limit(ratelimit.FIELDPULSE)
def carts_match(cart_id):
    code, out = carts_panel.request_match(_user_id(), cart_id)
    return jsonify(out), code


# Stage E6: fill the linked customer's EXISTING estimate. Every route only validates against
# the stored record and queues the worker (fieldpulse_sync.fill_cart_estimate): /fill =
# "Check again" (read-only preview), /fill/estimate {estimate_id} = the user's pick,
# /fill/apply {choices} = change only the planned lines (mode-gated), /fill/undo.
# /send (E4's Send, retired) is an alias of /fill for old app versions: never a write.
@app.post("/carts/<cart_id>/send")
@ratelimit.limit(ratelimit.FIELDPULSE)
def carts_send(cart_id):
    code, out = carts_panel.request_send(_user_id(), cart_id)
    return jsonify(out), code


@app.post("/carts/<cart_id>/fill")
@ratelimit.limit(ratelimit.FIELDPULSE)
def carts_fill_plan(cart_id):
    code, out = carts_panel.request_fill(_user_id(), cart_id, "plan")
    return jsonify(out), code


@app.post("/carts/<cart_id>/fill/<action>")
@ratelimit.limit(ratelimit.FIELDPULSE)
def carts_fill_action(cart_id, action):
    if action not in ("estimate", "apply", "undo"):
        return jsonify({"error": "Not found."}), 404
    code, out = carts_panel.request_fill(_user_id(), cart_id, action,
                                         request.get_json(silent=True))
    return jsonify(out), code


@app.post("/carts/<cart_id>/customer")
@ratelimit.limit(ratelimit.FIELDPULSE)
def carts_link_customer(cart_id):
    code, out = carts_panel.link_customer(_user_id(), cart_id,
                                          request.get_json(silent=True))
    return jsonify(out), code


# --- Startup ----------------------------------------------------------------

if __name__ == "__main__":
    bar = "─" * 64
    print(bar)
    print("Voice Intake Orchestrator")
    print(f"  Local URL:    http://localhost:{PORT}")
    print(f"  Bound to:     0.0.0.0:{PORT}  (reachable via ngrok)")
    print("  Endpoints:")
    print(f"    GET  /health                    (no auth)")
    print(f"    POST /process-transcript        (Clerk-protected — JSON)")
    print(f"    POST /test-with-sample          (Clerk-protected — smoke test)")
    print(f"    POST /process-consultation      (Clerk-protected — DEPRECATED, mock only)")
    print(f"    POST /test-consultation-sample  (Clerk-protected — smoke test)")
    print(f"    POST /consultation/upload-url   (Clerk-protected — presigned R2)")
    print(f"    POST /consultation/submit       (Clerk-protected — enqueue audio or paste job)")
    print(f"    GET  /job-status/<job_id>       (Clerk-protected — poll)")
    print(f"    GET  /jobs/recent               (Clerk-protected — history)")
    print(f"    GET  /app/customers             (Clerk-protected — picker list)")
    print(f"    GET  /me                        (Clerk-protected — {{is_admin}})")
    print(f"    GET  /admin/consultations[/<id>[/audio-url]]  (Clerk-protected)")
    print(f"    POST /admin/consultations/<id>/send|reprocess, DELETE /admin/consultations/<id>  (admin only)")
    print(f"    POST /admin/consultations/<id>/title  (rename a Quick record)")
    print(f"    POST /documents/upload-url, POST /documents/submit, GET /documents[/<id>]  (Clerk-protected — vendor PDFs)")
    print(f"    DELETE /documents/<id>, POST /documents/customers/<customer_id>/send  (admin only)")
    print(f"    GET  /documents/customers[/<customer_id>]  (Clerk-protected — vendor lists)")
    print(f"    POST /inbound/cart              (public — X-Inbound-Secret; Cloudflare Email Worker only)")
    print(f"    GET  /carts[/address|/<id>], DELETE /carts/<id>  (Clerk-protected — own Ferguson carts)")
    print(f"    POST /carts/<id>/match, POST /carts/<id>/customer  (Clerk-protected — link a cart to a customer)")
    print(f"    POST /carts/<id>/fill[/estimate|/apply|/undo]  (Clerk-protected — fill the customer's estimate, 202)")
    _o = auth.cors_origins()
    print(f"  CORS:         {_o if _o == '*' else ', '.join(_o) or '(no origin allowed)'}  (CORS_ALLOWED_ORIGINS)")
    print(f"  Admins:       {'configured' if auth.is_admin_configured() else 'NONE (set ADMIN_USER_IDS)'}")
    print(f"  Auth:         Authorization: Bearer <clerk-session-token>")
    print(f"  Authorized parties: {', '.join(_AUTHORIZED_PARTIES) or '(none — set CLERK_AUTHORIZED_PARTIES)'}")
    print("  Note: mock FieldPulse must be running on http://localhost:5000")
    print(bar)
    # debug=False → no auto-reloader re-running the pipeline during testing.
    app.run(host="0.0.0.0", port=PORT, debug=False)
