"""Vendor documents (stages P1b + P2): the request side of "Vendor documents" in
the app. Upload a vendor PDF for a customer, list/read the results, delete one;
per customer: the documents, the combined material list preview and its
FieldPulse status, and the manual "Send to FieldPulse".
OUR Postgres (jobs.vendor_documents, jobs.vendor_material_lists) + R2 (storage,
vendor-docs/) only: NO FieldPulse call of any kind here. The PDF is read and the
list is sent by the RQ worker (worker.process_vendor_document,
worker.sync_vendor_materials_job -> fieldpulse_sync), never inside a request.

Entry points, each returning (http_status, json_body) so the routes in
orchestrator.py stay one-liners (the route parses the customer with the same
helpers as /consultation/submit):

    upload_url(filename, size)
    submit(file_key, filename, customer_id, customer)
    list_documents(customer_id, offset, limit)
    document_detail(doc_id)
    delete_document(doc_id, user_id)          (+ queues the customer's list rebuild)
    list_customers()                          customers with documents + list status
    customer_detail(customer_id)              documents, preview, FieldPulse record
    request_send(customer_id)                 queue the manual send -> 202
    request_customer_fill(cid, action, body)  O3: fill the customer's EXISTING estimate from all
                                              its Onyx documents (plan / estimate / apply / undo
                                              -> 202; the worker does every FieldPulse call)
    set_item_removed(cid, body, removed)      O3: ✕ / Put back one item (list + fill) -> 202
    queue_fill_plan(doc) / queue_customer_fill_plan(cid)   O3 previews (best effort)
    request_fill(doc_id, action, body)        O2 document records: Undo only

Hidden in here: filename/size/key rules (PDF only, <= 20 MB, our vendor-docs/
prefix), the R2 size + content-type check (storage.check_upload), one row per upload, the compact list shape,
scrubbing every response (admin_panel.scrub) and the delete order (row first,
then the PDF, best effort).
"""

from __future__ import annotations

import logging
import os
import re
import sys

import fill_panel
import jobs
import queue_setup
import storage
from admin_panel import scrub
from observability import report
import vendor_materials
from fieldpulse_sync import (VENDOR_LIST_PREFIX, VENDOR_NOT_LINKED, customer_fill_problem,  # pure
                             customer_name, document_fill_problem, legacy_fill_problem,
                             vendor_list_notes)
from vendor_documents import MAX_PDF_BYTES   # 20 MB, the reader's own limit

logger = logging.getLogger("voice_intake.documents_panel")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

MAX_PAGE = 100
DEFAULT_PAGE = 50
_MAX_FILENAME = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def customer_display_name(customer):
    """Name to show for a customer snapshot (display_name, else first + last), or None.
    Also what the worker hands the reader for the job-name check."""
    c = customer if isinstance(customer, dict) else {}
    name = c.get("display_name")
    if isinstance(name, str) and name.strip():
        return name.strip()[:200]
    parts = [c.get(k).strip() for k in ("first_name", "last_name")
             if isinstance(c.get(k), str) and c.get(k).strip()]
    return " ".join(parts)[:200] or None


def _filename(raw):
    """Clean PDF filename (no path, no control chars, <= 200 chars) or None."""
    if not isinstance(raw, str):
        return None
    name = _CONTROL.sub("", os.path.basename(raw.replace("\\", "/"))).strip()
    if not name.lower().endswith(".pdf") or len(name) <= 4:
        return None
    if len(name) > _MAX_FILENAME:
        name = name[:_MAX_FILENAME - 4].rstrip() + ".pdf"
    return name


def _too_big():
    return 413, {"error": "The PDF is larger than 20 MB."}


# --- Upload ------------------------------------------------------------------------

def upload_url(filename, size):
    """Presigned PUT for a new vendor-docs/<uuid>.pdf key. The browser PUTs the
    file with Content-Type: application/pdf, then calls submit()."""
    if _filename(filename) is None:
        return 400, {"error": "Choose a PDF file (the name must end in .pdf)."}
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return 400, {"error": "'size' must be the file size in bytes."}
    if size > MAX_PDF_BYTES:
        return _too_big()
    try:
        up = storage.vendor_document_upload()
    except storage.StorageError as exc:
        logger.error("Vendor document upload URL failed: %s", exc)
        report(exc, "R2 upload URL generation failed (vendor document)")
        return 502, {"error": "Could not prepare the upload right now. Try again shortly."}
    logger.info("Issued vendor document upload URL: %s (%d bytes)", up["key"], size)
    return 200, {"key": up["key"], "url": up["url"],
                 "content_type": storage.VENDOR_DOC_CONTENT_TYPE}


def submit(file_key, filename, customer_id, customer):
    """After the PUT: check the object is ours, there and <= 20 MB, create the
    row, queue the read -> 202 {document_id, status}. Nothing is read here."""
    if not isinstance(file_key, str) or not storage.VENDOR_DOC_KEY_RE.match(file_key):
        return 400, {"error": "'file_key' is not a vendor document upload key."}
    name = _filename(filename)
    if name is None:
        return 400, {"error": "'filename' must be a PDF file name."}
    if not customer_id or not isinstance(customer, dict):
        return 400, {"error": "'customer' is required (pick the customer first)."}
    try:
        # S4: there, non-empty, stored as application/pdf (what the URL signed), <= 20 MB;
        # a rejected object is deleted by check_upload (best effort), no row is created.
        problem, size = storage.check_upload(file_key, {storage.VENDOR_DOC_CONTENT_TYPE},
                                             MAX_PDF_BYTES)
    except storage.StorageError as exc:
        logger.error("Vendor document HEAD check failed: %s", exc)
        report(exc, "R2 HEAD check on vendor document submit failed")
        return 502, {"error": "Could not check the upload right now. Try again shortly."}
    if problem == "missing":
        return 404, {"error": "The upload was not found. Upload the PDF again."}
    if problem == "empty":
        return 400, {"error": "The uploaded file is empty."}
    if problem == "wrong_type":
        return 400, {"error": "The upload is not a PDF (wrong file type). Upload the PDF again."}
    if problem == "too_large":
        return _too_big()
    if problem is not None:
        return 400, {"error": "The upload could not be accepted. Upload the PDF again."}
    try:
        doc = jobs.create_vendor_document(file_key, filename=name, file_size=size,
                                          customer_id=customer_id, customer=customer)
    except Exception as exc:  # noqa: BLE001 — UniqueViolation: this upload was already submitted
        if type(exc).__name__ == "UniqueViolation":
            return 409, {"error": "This upload was already submitted."}
        raise
    try:
        queue_setup.enqueue_vendor_document(doc["id"])
    except Exception as exc:  # noqa: BLE001 — Redis down etc.
        logger.error("[%s] could not queue vendor document: %s", doc["id"], exc)
        report(exc, "Could not queue vendor document", job_id=doc["id"])
        jobs.update_vendor_document(doc["id"], "failed",
                                    error="Could not queue the document for reading. "
                                          "Delete it and upload it again.")
        return 503, {"error": "Could not queue the document. Try again shortly.",
                     "document_id": doc["id"]}
    logger.info("[%s] vendor document queued (customer_id=%s)", doc["id"], customer_id)
    return 202, {"document_id": doc["id"], "status": doc["status"]}


# --- Read ----------------------------------------------------------------------------

def _int(v, default):
    if v is None or v == "":
        return default
    return int(v)


def list_documents(customer_id=None, offset=0, limit=DEFAULT_PAGE):
    """Newest first; compact rows only (no lines/checks)."""
    try:
        offset = max(0, _int(offset, 0))
        limit = max(1, min(_int(limit, DEFAULT_PAGE), MAX_PAGE))
    except (TypeError, ValueError):
        return 400, {"error": "'offset' and 'limit' must be integers"}
    page = jobs.list_vendor_documents(customer_id=customer_id, offset=offset, limit=limit)
    items = [{
        "id": r["id"],
        "created_at": r.get("created_at"),
        "status": r.get("status"),
        "customer_id": r.get("customer_id"),
        "customer_name": customer_display_name(r.get("customer")),
        "filename": r.get("filename"),
        "vendor": r.get("vendor"),
        "document_type": r.get("document_type"),
        "line_count": r.get("line_count"),
        "warn_count": r.get("warn_count"),
        "error": r.get("error"),
        "stuck": bool(r.get("stuck")),
    } for r in page["items"]]
    return 200, scrub({"items": items, "total": page["total"], "offset": offset,
                       "limit": limit})


def _can_delete(doc):
    return doc.get("status") not in ("queued", "processing") or bool(doc.get("stuck"))


def document_detail(doc_id):
    """The full row (result = the reader's output), scrubbed; no storage keys/links."""
    doc = jobs.get_vendor_document(doc_id)
    if doc is None:
        return 404, {"error": f"Document not found: {doc_id}"}
    result = doc.get("result") if isinstance(doc.get("result"), dict) else None
    return 200, scrub({
        "id": doc["id"],
        "status": doc.get("status"),
        "error": doc.get("error"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
        "customer_id": doc.get("customer_id"),
        "customer": doc.get("customer"),
        "customer_name": customer_display_name(doc.get("customer")),
        "filename": doc.get("filename"),
        "file_size": doc.get("file_size"),
        "stuck": bool(doc.get("stuck")),
        "can_delete": _can_delete(doc),
        "result": result,
        # O2: only an Onyx order preview fills an estimate (other vendors: later).
        **_fill_fields(doc),
    })


# --- Delete --------------------------------------------------------------------------

def _remove_pdf(doc_id, key):
    """Best-effort R2 delete; logged + reported on failure. 'deleted' | 'failed'."""
    try:
        storage.delete_audio(key)          # generic R2 object delete (bounded client)
        return "deleted"
    except Exception as exc:  # noqa: BLE001 — never undo what already happened
        logger.error("[%s] vendor PDF %s was not removed from R2: %s", doc_id or "-", key, exc)
        report(exc, "R2 vendor document delete failed", job_id=doc_id)
        return "failed"


def delete_document(doc_id, user_id=None):
    """Delete the row (refused while queued/processing, unless stuck; O2: refused while an
    estimate fill is queued/running or a write it sent is unconfirmed, like F-132 for carts),
    then the PDF in R2 (best effort). Never FieldPulse."""
    from fieldpulse_sync import FILL_UNRESOLVED
    # The fill guard (job lease "doc:<id>", a request queued < 5 min ago, an unconfirmed
    # write) is checked under the row lock in the same transaction as the DELETE.
    out = jobs.delete_vendor_document(doc_id, unresolved=FILL_UNRESOLVED)
    if out is None:
        return 404, {"error": f"Document not found: {doc_id}"}
    if not out["deleted"]:
        return 409, {"error": out["reason"]}
    key = out["document"].get("file_key")
    file_status = _remove_pdf(doc_id, key) if key else "none"
    logger.info("[%s] vendor document deleted (file %s)", doc_id, file_status)  # no user id (F-118)
    # Rebuild the customer's combined list without it (worker; best effort).
    queued = _queue_list(out["document"].get("customer_id"), False,
                         out["document"].get("customer"), doc_id)
    queue_customer_fill_plan(out["document"].get("customer_id"))       # O3, best effort
    return 200, {"deleted": True, "id": doc_id, "file": file_status,
                 "materials": "queued" if queued else "not_queued"}


# --- Per customer: combined vendor list (stage P2) ----------------------------------------

_ATTENTION = ("failed", "unknown", "needs_config")
_STALE_SENDING_S = 300
_SYNC_PENDING_S = 300        # a done document newer than the list record: sync on its way
LIST_LABELS = {"not_sent": "Not sent", "dry_run": "Dry run", "held": "Held (dry run)",
               "sent": "Sent", "attention": "Needs attention", "sending": "Sending…"}


def _age_s(iso):
    from datetime import datetime, timezone
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except (TypeError, ValueError):
        return None


def list_status(status, updated_at=None, create_pending=False):
    """The FieldPulse list status for the app: not_sent | dry_run | held | sent |
    attention | sending. A fresh 'sending' wins; then an unresolved create
    (create_pending) is always attention, whatever the last run recorded; 'sending'
    older than 5 min = the worker died mid-send -> attention."""
    if status == "sending":
        age = _age_s(updated_at)
        return "sending" if age is not None and age <= _STALE_SENDING_S else "attention"
    if create_pending or status in _ATTENTION:
        return "attention"
    if status in ("sent", "dry_run", "held"):
        return status
    return "not_sent"


def sync_pending(last_done_at, list_updated_at):
    """True while a document finished recently (5 min) and the list record is older:
    its automatic sync is queued or running, so the app keeps refreshing (F-80)."""
    age = _age_s(last_done_at)
    if age is None or age > _SYNC_PENDING_S:
        return False
    return list_updated_at is None or (_age_s(list_updated_at) or 0) > age


def _queue_list(customer_id, manual, customer, ref):
    if not customer_id:
        return False
    try:
        queue_setup.enqueue_vendor_materials(customer_id, manual, customer)
        return True
    except Exception as exc:  # noqa: BLE001 — Redis down etc.
        logger.error("[%s] could not queue the vendor material list update: %s",
                     ref or customer_id, type(exc).__name__)
        report(exc, "Could not queue vendor material sync", job_id=ref)
        return False


def list_customers():
    """Customers that have vendor documents, newest upload first."""
    rows = jobs.list_vendor_document_customers()
    items = []
    for r in rows:
        key = list_status(r.get("list_status"), r.get("list_updated_at"),
                          r.get("create_pending"))
        items.append({
            "customer_id": r["customer_id"],
            "customer_name": customer_display_name(r.get("customer")),
            "document_count": r.get("document_count"),
            "last_upload_at": r.get("last_upload_at"),
            "processing_count": r.get("processing_count"),
            "warn_count": r.get("warn_count"),
            "fieldpulse_status": key,
            "fieldpulse_label": LIST_LABELS[key],
            "fieldpulse_list_id": r.get("fieldpulse_list_id"),
            "sync_pending": sync_pending(r.get("last_done_at"), r.get("list_updated_at")),
        })
    return 200, scrub({"items": items, "total": len(items)})


def _compact(doc):
    r = doc.get("result") if isinstance(doc.get("result"), dict) else {}
    lines, checks = r.get("lines"), r.get("checks")
    return {
        "id": doc["id"], "created_at": doc.get("created_at"), "status": doc.get("status"),
        "filename": doc.get("filename"), "vendor": r.get("vendor"),
        "document_type": r.get("document_type"),
        "line_count": len(lines) if isinstance(lines, list) else None,
        "warn_count": sum(1 for c in checks if isinstance(c, dict) and c.get("level") == "warn")
        if isinstance(checks, list) else None,
        "error": (doc.get("error") or "")[:300] or None, "stuck": bool(doc.get("stuck")),
    }


def customer_detail(customer_id):
    """The customer page: snapshot, documents (newest first), the combined preview
    (vendor_materials.build_material_list = exactly the lines that will be sent) and
    the FieldPulse list record. 404 when the customer has neither."""
    docs = jobs.list_customer_vendor_documents(customer_id)
    record = jobs.get_vendor_material_list(customer_id)
    fill = jobs.get_customer_fill(customer_id)
    if not docs and record is None and not fill.get("estimate_fill"):
        return 404, {"error": f"No vendor documents for customer {customer_id}"}
    customer = next((d["customer"] for d in reversed(docs) if isinstance(d.get("customer"), dict)),
                    None)
    name = customer_display_name(customer)
    # O3: the removed items are left out of the preview (= the list sent) and of the fill.
    built = vendor_materials.build_material_list(docs, fill.get("removed_items"))
    rec = record or {}
    key = list_status(rec.get("status"), rec.get("updated_at"), rec.get("create_pending"))
    done_at = max((d.get("updated_at") or "" for d in docs if d.get("status") == "done"),
                  default="") or None
    return 200, scrub({
        "customer_id": customer_id,
        "customer": customer,
        "customer_name": name,
        "documents": [_compact(d) for d in reversed(docs)],
        "processing_count": sum(1 for d in docs if d.get("status") in ("queued", "processing")
                                and not d.get("stuck")),
        "sync_pending": sync_pending(done_at, rec.get("updated_at")),
        "preview": {
            **built,
            # The list's title + notes text exactly as sent (built["notes"] are inside it).
            "title": (VENDOR_LIST_PREFIX + customer_name({"customer": customer,
                                                          "customer_id": customer_id}))[:255],
            "notes": vendor_list_notes(built["document_count"], built["notes"]),
        },
        "fieldpulse": {
            "status": key, "label": LIST_LABELS[key], "raw_status": rec.get("status"),
            "list_id": rec.get("fieldpulse_list_id"), "mode": rec.get("mode"),
            "create_pending": bool(rec.get("create_pending")), "held": bool(rec.get("held")),
            "last_error": rec.get("last_error"), "updated_at": rec.get("updated_at"),
            "last_request": rec.get("last_request"), "last_response": rec.get("last_response"),
            "history": rec.get("history") or [],
        },
        **_customer_fill_fields(customer_id, docs, fill),
    })


def request_send(customer_id, user_id=None):
    """Queue the manual "Send to FieldPulse" for this customer's list -> 202. The
    worker's FIELDPULSE_WRITE_MODE still decides whether anything is sent."""
    docs = jobs.list_customer_vendor_documents(customer_id, limit=1)
    if not docs and jobs.get_vendor_material_list(customer_id) is None:
        return 404, {"error": f"No vendor documents for customer {customer_id}"}
    if not _queue_list(customer_id, True, None, None):
        return 503, {"error": "Could not queue the send. Try again shortly."}
    logger.info("[customer %s] manual vendor list send queued", customer_id)  # no user id (F-118)
    return 202, {"status": "queued", "customer_id": customer_id}


# --- O3: fill the customer's EXISTING estimate from the customer's Onyx documents -----------
#
# The same engine as Ferguson carts. Since O3 the fill lives on the CUSTOMER page
# (fieldpulse_sync.fill_customer_estimate: every done Onyx document of the customer, minus the
# items the user removed). The document page only shows an earlier O2 record (history) and
# still lets an admin Undo it (fieldpulse_sync.fill_document_estimate); no new Apply there.

FILL_ON_CUSTOMER_PAGE = "Fill the estimate from the customer page."
_ITEM_KEY_RE = re.compile(r"^doc_[0-9a-f]{12}:[0-9]{1,4}\Z")


def _int_id(cid):
    cid = str(cid or "")
    return cid if cid.isdigit() and len(cid) <= 18 else None


def _int_customer(doc):
    return _int_id(doc.get("customer_id"))


def _is_onyx(doc):
    r = doc.get("result") if isinstance(doc.get("result"), dict) else {}
    return isinstance(r.get("onyx"), dict)


def _fill_fields(doc):
    """Document page (O3): {"fill_customer_page": customer_id} for an Onyx document, plus the
    earlier O2 record ("fill", history + Undo only) when it has one; {} otherwise."""
    if not _is_onyx(doc) and not isinstance(doc.get("estimate_fill"), dict):
        return {}
    out = {"fill_customer_page": doc.get("customer_id"), "fill_note": FILL_ON_CUSTOMER_PAGE}
    rec = doc.get("estimate_fill")
    if isinstance(rec, dict) and (rec.get("state") or rec.get("applied") or rec.get("history")):
        v = fill_panel.view(rec, doc.get("status") == "done", None, "document")
        # F-148: an unconfirmed earlier write is re-checked (read-only) by the CUSTOMER page's
        # Check again; nothing new is applied or checked here.
        v.update(can_apply=False, can_check=False, can_choose=False, problem=FILL_ON_CUSTOMER_PAGE)
        out["fill"] = v
    return out


def _legacy_blocks(docs):
    from fieldpulse_sync import _CustomerDocsSource
    return _CustomerDocsSource("x").legacy_blockers({"documents": docs})


def _job_name_warnings(docs):
    out = []
    for d in docs:
        r = d.get("result") if isinstance(d.get("result"), dict) else {}
        if not isinstance(r.get("onyx"), dict) or d.get("status") != "done":
            continue
        msg = next((c.get("message") for c in r.get("checks") or []
                    if isinstance(c, dict) and c.get("code") == "job_name_mismatch"), None)
        if msg:
            out.append({"document_id": d.get("id"), "filename": d.get("filename"),
                        "job_name": r.get("job_name"), "message": msg})
    return out


def _customer_fill_fields(customer_id, docs, fill):
    """Customer page (O3): {"fill", "fill_eligible", "job_name_warnings"} when the customer has
    an Onyx document or a fill record; {} otherwise."""
    rec = (fill or {}).get("estimate_fill")
    if not any(_is_onyx(d) for d in docs) and not isinstance(rec, dict):
        return {}
    removed = (fill or {}).get("removed_items") or []
    problem = customer_fill_problem(docs, removed)
    if problem is None and _int_id(customer_id) is None:
        problem = f"{VENDOR_NOT_LINKED}."
    # F-147: an earlier write (applied record) stays recoverable without usable products or
    # documents: Undo + a read-only Check again; only a NEW preview / Apply needs them.
    applied = isinstance(rec, dict) and isinstance(rec.get("applied"), dict)
    # F-151: an unconfirmed earlier (O2) document write keeps the read-only Check again (it
    # re-checks that write first) whatever was removed.
    applied = applied or any(b["why"] == "unconfirmed" for b in _legacy_blocks(docs))
    eligible = bool(docs) or applied
    view = fill_panel.view(rec, eligible, None if (applied and problem and _int_id(customer_id))
                           else problem, "customer")
    if problem:
        view["can_apply"] = False
        view["content_problem"] = problem
    # F-148: an earlier document fill that is unconfirmed / can still be undone blocks Apply.
    est_id = (view.get("estimate") or {}).get("id")
    blocked = legacy_fill_problem(docs, est_id)
    if blocked:
        view["can_apply"] = False
    view["apply_blocked"] = blocked
    return {"fill": view, "fill_eligible": bool(bool(docs) and problem is None),
            "job_name_warnings": _job_name_warnings(docs)}


def _queue_fill(doc_id, action, choices=None, expect=None):
    """Mark an O2 document request pending and queue it (Undo of an earlier O2 Apply)."""
    from datetime import datetime, timezone
    jobs.set_document_fill_pending(doc_id, {"action": action,
                                            "at": datetime.now(timezone.utc).isoformat()})
    try:
        queue_setup.enqueue_document_fill(doc_id, action, choices, expect)
        return True
    except Exception as exc:  # noqa: BLE001 - Redis down etc.
        logger.error("[%s] could not queue the estimate %s (%s)", doc_id, action,
                     type(exc).__name__)
        report(exc, "Could not queue document estimate fill", job_id=doc_id)
        jobs.set_document_fill_pending(doc_id, None)
        return False


def _queue_customer_fill(customer_id, action, choices=None, expect=None):
    from datetime import datetime, timezone
    jobs.set_customer_fill_pending(customer_id, {"action": action,
                                                 "at": datetime.now(timezone.utc).isoformat()})
    try:
        queue_setup.enqueue_customer_fill(customer_id, action, choices, expect)
        return True
    except Exception as exc:  # noqa: BLE001 - Redis down etc.
        logger.error("[customer %s] could not queue the estimate %s (%s)", customer_id, action,
                     type(exc).__name__)
        report(exc, "Could not queue customer estimate fill", job_id=str(customer_id))
        jobs.set_customer_fill_pending(customer_id, None)
        return False


def queue_customer_fill_plan(customer_id):
    """O3: the read-only preview for a customer (after an Onyx read, a delete, a remove /
    put back). Only for a real FieldPulse customer id that has an Onyx document or a fill
    record. Never raises; True if queued."""
    try:
        cid = _int_id(customer_id)
        if cid is None:
            return False
        docs = jobs.list_customer_vendor_documents(cid)
        fill = jobs.get_customer_fill(cid)
        if not any(_is_onyx(d) for d in docs) and not (fill or {}).get("estimate_fill"):
            return False
        return _queue_customer_fill(cid, "plan")
    except Exception as exc:  # noqa: BLE001 - never changes a document
        logger.error("[customer %s] could not queue the estimate preview (%s)", customer_id,
                     type(exc).__name__)
        return False


def queue_fill_plan(doc):
    """The worker hook after a document is read: an Onyx order preview the app could read
    queues its CUSTOMER's preview (O3). Never raises."""
    if not isinstance(doc, dict) or document_fill_problem(doc) or _int_customer(doc) is None:
        return False
    # F-150: the source_rev bump happened in the same transaction as the "done" update
    # (jobs.update_vendor_document); queueing the preview stays best effort.
    return queue_customer_fill_plan(doc.get("customer_id"))


def request_fill(doc_id, action, body=None):
    """O2 document routes, kept for earlier records: only Undo of an earlier document Apply
    (admin route); Check again / estimate / Apply -> 409 "Fill the estimate from the customer
    page". No FieldPulse I/O here."""
    doc = jobs.get_vendor_document(doc_id)
    if doc is None:
        return 404, {"error": f"Document not found: {doc_id}"}
    fields = _fill_fields(doc)
    view = fields.get("fill")
    if view is None or action != "undo":
        return 409, {"error": FILL_ON_CUSTOMER_PAGE, "customer_id": doc.get("customer_id")}
    code, out = fill_panel.parse(view, action, body, "document")
    if code is not None:
        return code, out
    if not _queue_fill(doc_id, out["job"], out["choices"], out["expect"]):
        return 503, {"error": "Couldn't queue it right now. Try again shortly."}
    return 202, {"status": "queued", "id": doc_id, "action": out["job"]}


def request_customer_fill(customer_id, action, body=None):
    """POST /documents/customers/<id>/fill (Check again), /fill/estimate {estimate_id},
    /fill/apply {choices, preview_id, estimate_id}, /fill/undo {estimate_id, snapshot_id}
    -> 202 queued (Apply / Undo admin-only: the route). No FieldPulse I/O here."""
    docs = jobs.list_customer_vendor_documents(customer_id)
    fill = jobs.get_customer_fill(customer_id)
    fields = _customer_fill_fields(customer_id, docs, fill)
    if not fields:
        return (404, {"error": f"No vendor documents for customer {customer_id}"}) if not docs \
            else (409, {"error": fieldpulse_customer_no_onyx()})
    view = fields["fill"]
    recovery = action == "plan" and view["can_check"]       # F-147: re-check an earlier write
    if action in ("plan", "estimate", "apply") and not fields["fill_eligible"] and not recovery:
        return 409, {"error": view.get("content_problem") or view["problem"]
                     or "This customer can't fill an estimate."}
    if action == "apply" and view.get("apply_blocked"):
        return 409, {"error": view["apply_blocked"]}                    # F-148
    code, out = fill_panel.parse(view, action, body, "customer")
    if code is not None:
        return code, out
    if action == "estimate":
        rec = (fill or {}).get("estimate_fill") or {}
        jobs.set_customer_fill_pending(customer_id, rec.get("pending"),
                                       chosen_estimate_id=out["chosen"])
    if not _queue_customer_fill(customer_id, out["job"], out["choices"], out["expect"]):
        return 503, {"error": "Couldn't queue it right now. Try again shortly."}
    return 202, {"status": "queued", "customer_id": customer_id, "action": out["job"]}


def fieldpulse_customer_no_onyx():
    from fieldpulse_sync import CUSTOMER_NO_ONYX
    return CUSTOMER_NO_ONYX


def set_item_removed(customer_id, body, removed):
    """POST /documents/customers/<id>/items/remove|restore {key}: leave one item out of BOTH
    the estimate fill and the "Vendor materials" list (or put it back). The document and its
    PDF are untouched. Queues the list sync (automatic rules: held / create_pending still
    apply) and a fill preview -> 202."""
    key = body.get("key") if isinstance(body, dict) else None
    if not isinstance(key, str) or not _ITEM_KEY_RE.match(key):
        return 400, {"error": "Pick an item from the combined list."}
    docs = jobs.list_customer_vendor_documents(customer_id)
    if not docs:
        return 404, {"error": f"No vendor documents for customer {customer_id}"}
    current = jobs.get_customer_fill(customer_id).get("removed_items") or []
    if removed:
        doc_id, idx = key.rsplit(":", 1)
        doc = next((d for d in docs if d.get("id") == doc_id), None)
        lines = (doc or {}).get("result", {}).get("lines") if isinstance((doc or {}).get("result"), dict) else None
        if not isinstance(lines, list) or int(idx) >= len(lines):
            return 404, {"error": "That item isn't in this customer's documents any more."}
    elif key not in current:
        return 404, {"error": "That item isn't removed."}
    keys = jobs.set_removed_item(customer_id, key, removed)
    if keys is None:                # F-146: an Apply is writing the estimate right now
        return 409, {"error": "An Apply is changing the estimate right now. Try again in a "
                              "minute."}
    customer = next((d["customer"] for d in reversed(docs) if isinstance(d.get("customer"), dict)),
                    None)
    listed = _queue_list(customer_id, False, customer, None)
    planned = queue_customer_fill_plan(customer_id)
    logger.info("[customer %s] item %s %s", customer_id, key, "removed" if removed else "put back")
    return 202, {"status": "queued", "customer_id": customer_id, "removed_items": keys,
                 "materials": "queued" if listed else "not_queued",
                 "fill": "queued" if planned else "not_queued"}
