"""Admin panel data for Nick and Mike (stage 3): every consultation, in full,
from OUR Postgres only (consultation_jobs + fieldpulse_writes). Never reads
the mock or FieldPulse, and never talks to FieldPulse: "Send to FieldPulse" /
"Retry" only queues a worker job, and "Delete" removes the consultation from
OUR database (+ its R2 audio) only; whatever is in FieldPulse stays there.

Four entry points, each returning (http_status, json_body) so the routes in
orchestrator.py stay one-liners:

    list_consultations(search, fp_filter, offset, limit)
    consultation_detail(job_id)
    request_manual_send(job_id, user_id, user_name)
    audio_url(job_id)
    delete_consultation(job_id, user_id)
    request_reprocess(job_id)          ("Process again" for a FAILED consultation)
    reprocess_makes_summary(job_id)    (will that Process again cost an AI summary call?)
    rename_consultation(job_id, title) (rename a Quick record)

Hidden in here: the FieldPulse status of a consultation (one label per row,
computed from the write rows + the stored sync summary, legacy mock jobs
included), the record/upload/paste source, display names, search and
filter, and scrubbing anything secret-looking out of every response.

Who may use it: every signed-in Clerk user (only Nick and Mike have accounts
today). Deliberate stage-3 decision; add a role check here when that changes.
"""

from __future__ import annotations

import logging
import re
import sys
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

import jobs
import queue_setup
import storage
from fieldpulse_sync import SEND_MODES, material_config_gap
from observability import report

logger = logging.getLogger("voice_intake.admin_panel")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

SCAN_LIMIT = 2000           # newest rows searched/filtered by the list (trial volume)
MAX_PAGE = 100
DEFAULT_PAGE = 50
_SEND_DEDUPE = timedelta(minutes=10)   # a queued send younger than this is reused

# FieldPulse status per consultation (one value per row in the list).
FP_LABELS = {
    "succeeded": "Sent to FieldPulse",
    "partial": "Partly sent",
    "failed": "Failed",
    "sent": "Sent, no answer",
    "held": "Held (send by hand)",
    "dry_run": "Dry run (not sent)",
    "not_sent": "Not sent",
    "pending": "Pending",
    "not_attempted": "Not attempted",
    "legacy_mock": "Legacy (mock only)",
}
# "Needs attention": something Mike should look at in FieldPulse or retry.
# `sent` = the request went out but no answer came back (may or may not exist).
ATTENTION = ("failed", "partial", "held", "sent")
_FILTERS = set(FP_LABELS) | {"attention", ""}
SUMMARY_SHOWN_CHARS = 10000   # = extractor.SUMMARY_MAX_CHARS (long recordings: sections)
TITLE_MAX = 80                # a Quick record's name, as typed by a user


# --- Small shaping helpers ----------------------------------------------------

def _dict(v):
    return v if isinstance(v, dict) else {}


def _text(v, limit=200):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        v = str(v)
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v[:limit] if v else None


def _quick_title(row):
    """A Quick record's name (consultation_jobs.title), or None (shown as "Quick record")."""
    if row.get("mode") != jobs.TRANSCRIPT_ONLY:
        return None
    return _text(row.get("title"), TITLE_MAX)


_SPACES = re.compile(r"\s+")


def clean_title(value):
    """A typed name for a Quick record: every control / format character removed (tabs and
    line breaks become spaces), spaces collapsed, trimmed. Returns the text or None when
    nothing visible is left (AI-3: a lone emoji joiner / filler letter is blank). Length =
    code points, the same count as the app's quickRecord.checkTitle. The length rule
    (1..TITLE_MAX) is the caller's."""
    if not isinstance(value, str):
        return None
    out = []
    for ch in value:
        cat = unicodedata.category(ch)
        if ch in "\t\n\r\v\f" or cat in ("Zl", "Zp"):
            out.append(" ")
        elif cat[0] == "C" and ch != "\u200d":     # keep the emoji joiner only
            continue
        else:
            out.append(ch)
    text = _SPACES.sub(" ", "".join(out)).strip()
    return text if any(_visible(ch) for ch in text) else None


# AI-3: letters that draw nothing (Hangul / halfwidth fillers, blank Braille, Mongolian vowel
# separator). A name made only of these, spaces, format characters or combining marks is blank.
_BLANK_LETTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800\u180e")


def _visible(ch):
    return unicodedata.category(ch)[0] not in "ZCM" and ch not in _BLANK_LETTERS


def _customer_name(customer, client_name=None, customer_id=None):
    c = _dict(customer)
    name = _text(c.get("display_name"))
    if not name:
        name = " ".join(p for p in (_text(c.get("first_name")), _text(c.get("last_name"))) if p)
    if name:
        return name
    if _text(client_name):
        return f"{_text(client_name)} (name heard in the consultation)"
    if _text(customer_id):
        return f"Customer {_text(customer_id)}"
    return None


def source_kind(source, has_audio, has_paste, input_=None):
    """record | upload | paste | audio (old jobs: record or upload, not stored) | unknown."""
    s = (source or "").lower() if isinstance(source, str) else ""
    if has_paste or input_ == "paste" or s.endswith("-paste"):
        return "paste"
    if s.endswith("-upload"):
        return "upload"
    if s.endswith("-record"):
        return "record"
    if has_audio or input_ == "audio":
        return "audio"
    return "unknown"


def _close_score(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return v if 1 <= v <= 10 else None


def fieldpulse_status(job_status, sync, writes, legacy_mock):
    """One FieldPulse status for a consultation. The write rows (source of
    truth for what went out) win; then the stored sync summary; then legacy."""
    rows = [w for w in (writes or []) if isinstance(w, dict)]
    active = {w.get("status") for w in rows if w.get("status") != "skipped"}
    # Material list skipped only for the missing placeholder env var in a send mode:
    # owed, so a sent comment/task shows as partial (Needs attention + Retry).
    if any(material_config_gap(w) and w.get("mode") in SEND_MODES for w in rows):
        active.add("needs_config")
    if "sent" in active:
        return "sent"
    if "succeeded" in active:
        return "partial" if active - {"succeeded"} else "succeeded"
    if "failed" in active:
        return "failed"
    sync = _dict(sync)
    s = sync.get("status")
    steps = [st for st in (sync.get("steps") or []) if isinstance(st, dict)]
    if s == "blocked" and any(st.get("status") == "held" for st in steps):
        return "held"
    if s in ("succeeded", "partial", "failed", "dry_run"):
        return s
    if s in ("off", "skipped", "blocked"):
        return "not_sent"
    if "planned" in active:
        return "dry_run" if any(w.get("mode") == "dry_run" for w in rows) else "not_sent"
    if s == "pending" or job_status in ("queued", "processing"):
        return "pending"
    if legacy_mock:
        return "legacy_mock"
    return "not_attempted"


def _needs_attention(job_status, fp):
    return fp in ATTENTION or job_status == "failed"


# --- Secret scrubbing (applied to every admin response) -----------------------

_SECRET_KEY = re.compile(
    r"(^|[_-])(api[_-]?key|apikey|authorization|secret|password|passwd|token|"
    r"access[_-]?key|cookie|headers?|credentials?)$", re.I)
_PRESIGNED = re.compile(r"https?://\S*X-Amz-(Signature|Credential)=\S*", re.I)


def scrub(value):
    """Drop secret-looking keys and blank out presigned URLs, recursively."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()
                if not (isinstance(k, str) and _SECRET_KEY.search(k))}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, str) and "X-Amz-" in value:
        return _PRESIGNED.sub("[signed link removed]", value)
    return value


# --- List ------------------------------------------------------------------------

def _list_item(r):
    fp = fieldpulse_status(r.get("status"), r.get("sync"), r.get("writes"), r.get("legacy_mock"))
    customer = _dict(r.get("customer"))
    last = _dict(r.get("last_manual_send"))
    return {
        "id": r["id"],
        "created_at": r.get("created_at"),
        "status": r.get("status"),
        "error": r.get("error"),
        "customer_id": r.get("customer_id"),
        "customer_name": _customer_name(customer, r.get("client_name"), r.get("customer_id")),
        "source": source_kind(r.get("source"), r.get("has_audio"), r.get("has_paste"),
                              r.get("input")),
        "transcript_only": r.get("mode") == jobs.TRANSCRIPT_ONLY,
        "title": _quick_title(r),
        "project_type": _text(r.get("project_type"), 40),
        "close_score": _close_score(r.get("close_score")),
        "fieldpulse_status": fp,
        "fieldpulse_label": FP_LABELS[fp],
        "needs_attention": _needs_attention(r.get("status"), fp),
        "manual_send": ({"status": _text(last.get("status"), 20),
                         "requested_at": _text(last.get("requested_at"), 40)}
                        if last else None),
        "_search": " ".join(x for x in (
            _text(customer.get("display_name")), _text(customer.get("first_name")),
            _text(customer.get("last_name")), _text(r.get("client_name")),
            _text(r.get("customer_id")), _quick_title(r), r["id"]) if x).lower(),
    }


def list_consultations(search="", fp_filter="", offset=0, limit=DEFAULT_PAGE):
    """Newest first. Summaries only (never transcripts / comment text)."""
    fp_filter = (fp_filter or "").strip().lower()
    if fp_filter not in _FILTERS:
        return 400, {"error": f"Unknown filter {fp_filter!r}"}
    try:
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), MAX_PAGE))
    except (TypeError, ValueError):
        return 400, {"error": "'offset' and 'limit' must be integers"}
    needle = (search or "").strip().lower()[:100]

    rows = jobs.list_jobs_for_admin(SCAN_LIMIT)
    items = [_list_item(r) for r in rows]
    counts = {"all": len(items), "attention": sum(1 for i in items if i["needs_attention"])}
    for i in items:
        counts[i["fieldpulse_status"]] = counts.get(i["fieldpulse_status"], 0) + 1
    if needle:
        items = [i for i in items if needle in i["_search"]]
    if fp_filter == "attention":
        items = [i for i in items if i["needs_attention"]]
    elif fp_filter:
        items = [i for i in items if i["fieldpulse_status"] == fp_filter]
    page = items[offset:offset + limit]
    for i in page:
        i.pop("_search", None)
    return 200, scrub({
        "items": page, "total": len(items), "offset": offset, "limit": limit,
        "counts": counts, "labels": FP_LABELS,
        "scan_limit": SCAN_LIMIT, "truncated": len(rows) >= SCAN_LIMIT,
    })


# --- Detail ----------------------------------------------------------------------

def consultation_detail(job_id):
    """Everything we hold about one consultation."""
    job = jobs.get_job(job_id)
    if job is None:
        return 404, {"error": f"Consultation not found: {job_id}"}
    result = _dict(job.get("result"))
    writes = jobs.list_fieldpulse_writes(job_id)
    sync = result.get("fieldpulse_sync") if isinstance(result.get("fieldpulse_sync"), dict) else None
    legacy = result.get("fieldpulse") if isinstance(result.get("fieldpulse"), dict) else None
    extraction = result.get("extraction") if isinstance(result.get("extraction"), dict) else None
    transcript = result.get("transcript") if isinstance(result.get("transcript"), str) else None
    if transcript is None and isinstance(job.get("transcript"), str):
        transcript = job["transcript"]           # pasted, not processed yet / failed
    customer = _dict(job.get("customer"))
    fp = fieldpulse_status(job.get("status"), sync, writes, legacy is not None)
    sends = result.get("fieldpulse_manual_sends")
    sends = [s for s in sends if isinstance(s, dict)] if isinstance(sends, list) else []

    # Last-resort raw view: the whole row, but long texts only once.
    raw = dict(job)
    if isinstance(raw.get("transcript"), str):
        raw["transcript"] = f"[pasted transcript, {len(raw['transcript']):,} characters: shown above]"
    if isinstance(raw.get("result"), dict) and isinstance(raw["result"].get("transcript"), str):
        raw["result"] = {**raw["result"], "transcript":
                         f"[{len(raw['result']['transcript']):,} characters: shown above]"}

    client = _dict(_dict(extraction).get("client"))
    return 200, scrub({
        "id": job["id"],
        "status": job.get("status"),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "source": source_kind(job.get("source"), bool(job.get("audio_key")),
                              bool(job.get("transcript")), result.get("input")),
        "source_raw": job.get("source"),
        "customer_id": job.get("customer_id"),
        "customer": customer or None,
        "customer_name": _customer_name(customer, client.get("name"), job.get("customer_id")),
        "has_audio": bool(job.get("audio_key")),
        # Quick record: transcript only (no extraction, never sent to FieldPulse).
        "transcript_only": job.get("mode") == jobs.TRANSCRIPT_ONLY,
        # Quick record plain summary (text) or why it couldn't be made ({message, at}).
        "title": _quick_title(job),
        "summary": _text(result.get("summary"), SUMMARY_SHOWN_CHARS) if job.get("mode") == jobs.TRANSCRIPT_ONLY else None,
        "summary_failure": (_dict(result.get("summary_failure")) or None
                            if job.get("mode") == jobs.TRANSCRIPT_ONLY else None),
        "fieldpulse_status": fp,
        "fieldpulse_label": FP_LABELS[fp],
        "needs_attention": _needs_attention(job.get("status"), fp),
        "can_send": job.get("status") == "done" and extraction is not None,
        # F-206 "Process again": only a failed job, from its saved transcript
        # (no new transcription) or else from its recording.
        "can_reprocess": _reprocess_refusal(job) is None,
        "reprocess_from": reprocess_source(job),
        "extraction_failure": (_dict(result.get("extraction_failure")) or None
                               if job.get("status") == "failed" else None),
        "fieldpulse_sync": sync,
        "fieldpulse_writes": writes,
        "manual_sends": sends,
        "legacy_fieldpulse": legacy,
        "extraction": extraction,
        "transcript": transcript,
        "transcription_seconds": result.get("transcription_seconds"),
        "raw": raw,
    })


# --- Actions ---------------------------------------------------------------------

def _parse_iso(s):
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def request_manual_send(job_id, user_id=None, user_name=None):
    """Queue an explicit manual FieldPulse send. Never sends anything here:
    the worker runs fieldpulse_sync(manual=True) under ITS write mode."""
    job = jobs.get_job(job_id)
    if job is None:
        return 404, {"error": f"Consultation not found: {job_id}"}
    result = _dict(job.get("result"))
    if job.get("status") != "done" or not isinstance(result.get("extraction"), dict):
        return 409, {"error": "Only a finished consultation with extracted details can be "
                              "sent to FieldPulse."}
    now = datetime.now(timezone.utc)
    sends = result.get("fieldpulse_manual_sends")
    last = sends[-1] if isinstance(sends, list) and sends and isinstance(sends[-1], dict) else {}
    when = _parse_iso(last.get("requested_at"))
    if last.get("status") == "queued" and when and now - when < _SEND_DEDUPE and last.get("id"):
        return 202, {"request_id": last["id"], "status": "queued", "already_queued": True}

    entry = {"id": f"ms_{uuid.uuid4().hex[:12]}", "status": "queued",
             "requested_at": now.isoformat(),
             "requested_by": _text(user_name, 120), "requested_by_user_id": _text(user_id, 64)}
    if not jobs.save_manual_send(job_id, entry):
        return 404, {"error": f"Consultation not found: {job_id}"}
    try:
        queue_setup.enqueue_manual_send(job_id, entry["id"])
    except Exception as exc:  # noqa: BLE001 — Redis down etc.
        logger.error("[%s] could not queue manual send: %s", job_id, exc)
        report(exc, "Could not queue manual FieldPulse send", job_id=job_id)
        jobs.save_manual_send(job_id, {"id": entry["id"], "status": "error",
                                       "finished_at": datetime.now(timezone.utc).isoformat(),
                                       "message": "Could not queue the send (the job queue is "
                                                  "unreachable). Nothing was sent. Try again."})
        return 503, {"error": "Could not queue the send. Nothing was sent. Try again shortly."}
    # No user id in logs (F-118); who asked is kept in the job's manual-send entry.
    logger.info("[%s] manual FieldPulse send queued (%s)", job_id, entry["id"])
    return 202, {"request_id": entry["id"], "status": "queued"}


def reprocess_source(job):
    """"transcript" when the row holds a transcript (pasted, or saved by an earlier
    run: extraction only, no Deepgram cost), else "recording" when it has audio,
    else None (nothing to process again)."""
    result = _dict(job.get("result"))
    for text in (job.get("transcript"), result.get("transcript")):
        if isinstance(text, str) and text.strip():
            return "transcript"
    return "recording" if job.get("audio_key") else None


def _summary_retry(job):
    """A DONE Quick record whose plain summary failed: "Process again" may make the
    summary again from the saved transcript (no new transcription)."""
    result = _dict(job.get("result"))
    return (job.get("status") == "done" and job.get("mode") == jobs.TRANSCRIPT_ONLY
            and bool(_dict(result.get("summary_failure")))
            and isinstance(result.get("transcript"), str) and bool(result["transcript"].strip()))


def _reprocess_refusal(job):
    """Why this job can't be processed again, or None. Runs under the row lock."""
    if _summary_retry(job):
        return None
    if job.get("status") != "failed":
        return "Only a consultation that failed can be processed again."
    if reprocess_source(job) is None:
        return ("This consultation can't be processed again: no recording or transcript "
                "is saved for it.")
    return None


def request_reprocess(job_id):
    """"Process again" for a FAILED consultation (or a DONE Quick record whose
    summary failed: the summary is made again): back to 'queued' (error cleared,
    the saved transcript kept) under the row lock, then the normal consultation job
    is queued. The worker reuses a saved transcript (extraction only) or else runs
    the whole job from the recording; FieldPulse sync then runs as for any job (its
    write mode and never-resend rules unchanged). No Claude / Deepgram / FieldPulse
    I/O here."""
    out = jobs.requeue_job(job_id, guard=_reprocess_refusal)
    if out is None:
        return 404, {"error": f"Consultation not found: {job_id}"}
    if not out["requeued"]:
        return 409, {"error": out["reason"]}
    source = reprocess_source(out["job"])
    try:
        queue_setup.enqueue_consultation(job_id)
    except Exception as exc:  # noqa: BLE001 — Redis down etc.
        logger.error("[%s] could not queue process again: %s", job_id, type(exc).__name__)
        report(exc, "Could not queue process again", job_id=job_id)
        try:
            if out["job"].get("status") == "done":
                # A Quick record's summary retry: back to done, result untouched.
                jobs.restore_failed_job(job_id, None, status="done")
            else:
                jobs.restore_failed_job(job_id, out["job"].get("error") or
                                        "Processing failed. Try Process again.")
        except Exception as exc2:  # noqa: BLE001
            logger.error("[%s] could not put the job back to failed: %s",
                         job_id, type(exc2).__name__)
            report(exc2, "Could not restore failed job after a queue error", job_id=job_id)
        return 503, {"error": "Could not start processing (the job queue is unreachable). "
                              "Try again shortly."}
    logger.info("[%s] process again queued (from %s)", job_id, source)
    return 202, {"id": job_id, "status": "queued", "from": source}


def reprocess_makes_summary(job_id):
    """True when Process again for this job would cost a plain-summary AI call (a Quick
    record that may be processed again now), so the route applies the AI budget first.
    A plain read, no lock: request_reprocess decides for real under the row lock."""
    job = jobs.get_job(job_id)
    return bool(job) and job.get("mode") == jobs.TRANSCRIPT_ONLY and _reprocess_refusal(job) is None


def rename_consultation(job_id, raw_title):
    """Rename a Quick record (any signed-in user). 400 bad title, 404 unknown job,
    409 not a Quick record; 200 {id, title}. The title is never logged."""
    if raw_title is not None and not isinstance(raw_title, str):
        return 400, {"error": "'title' must be text."}
    title = clean_title(raw_title)
    if title is None:
        return 400, {"error": "Type a name."}
    if len(title) > TITLE_MAX:
        return 400, {"error": f"Keep the name to {TITLE_MAX} characters or fewer."}
    out = jobs.rename_quick_job(job_id, title)
    if out is None:
        return 404, {"error": f"Consultation not found: {job_id}"}
    if out is False:
        return 409, {"error": "Only a quick record can be renamed."}
    logger.info("[%s] quick record renamed (%d chars)", job_id, len(title))
    return 200, {"id": job_id, "title": title}


def audio_url(job_id):
    """Short-lived (15 min) presigned GET link to the recording, if any."""
    job = jobs.get_job(job_id)
    if job is None:
        return 404, {"error": f"Consultation not found: {job_id}"}
    key = job.get("audio_key")
    if not key:
        return 404, {"error": "This consultation has no audio (it was pasted)."}
    try:
        url = storage.generate_download_url(key, expires_in=900)
    except storage.StorageError as exc:
        logger.error("[%s] audio url failed: %s", job_id, exc)
        report(exc, "Admin audio URL failed", job_id=job_id)
        return 502, {"error": "Could not create an audio link right now."}
    return 200, {"url": url, "expires_in": 900}


# A queued manual send younger than this blocks delete: the worker may be
# about to run (or running) sync_consultation for it. Longer than the dedupe
# window + the RQ job timeout (300s). An older 'queued' entry means the queue
# lost it (or it ran late); a late run on a deleted job finds no row and stops.
_SEND_IN_FLIGHT = timedelta(minutes=15)


def _delete_refusal(job, now=None):
    """Why this job can't be deleted right now, or None. Runs under the row lock."""
    if job.get("status") in ("queued", "processing"):
        return ("This consultation is still being processed. Wait until it is done or "
                "failed, then delete it.")
    now = now or datetime.now(timezone.utc)
    sends = _dict(job.get("result")).get("fieldpulse_manual_sends")
    for s in (sends if isinstance(sends, list) else []):
        if not isinstance(s, dict) or s.get("status") != "queued":
            continue
        when = _parse_iso(s.get("requested_at"))
        if when and now - when < _SEND_IN_FLIGHT:
            return ("A FieldPulse send for this consultation is queued or running. Wait "
                    "for it to finish, then delete it.")
    return None


def delete_consultation(job_id, user_id=None):
    """Hard-delete a consultation from OUR database (job row + its FieldPulse
    write records, one transaction), then best-effort delete its R2 audio.
    Never talks to FieldPulse: anything already sent there stays."""
    out = jobs.delete_job(job_id, guard=_delete_refusal)
    if out is None:
        return 404, {"error": f"Consultation not found: {job_id}"}
    if not out["deleted"]:
        return 409, {"error": out["reason"]}
    key = out["job"].get("audio_key")
    audio = "none"
    if key:
        try:
            storage.delete_audio(key)
            audio = "deleted"
        except Exception as exc:  # noqa: BLE001 — the DB delete already succeeded
            audio = "failed"
            logger.error("[%s] deleted, but its audio %s was not removed from R2: %s",
                         job_id, key, exc)
            report(exc, "R2 audio delete failed after consultation delete", job_id=job_id)
    logger.info("[%s] consultation deleted (%d FieldPulse write rows, audio %s)",
                job_id, out["writes_deleted"], audio)          # no user id in logs (F-118)
    return 200, {"deleted": True, "id": job_id, "audio": audio,
                 "fieldpulse_writes_deleted": out["writes_deleted"]}
