"""The request + view rules of an estimate fill, shared by Ferguson carts (E6, carts_panel)
and Onyx vendor documents (O2, documents_panel). Pure: no I/O, no FieldPulse, no queue.
fieldpulse_sync.fill_cart_estimate / fill_document_estimate do every FieldPulse call in the
worker; the panels only check a request against the stored record, mark it pending and queue.

    view(rec, eligible, problem, noun="cart") -> the app's `fill` object (state pill, plan,
        can_check / can_choose / can_apply / can_undo, fix_by_hand, delete_blocked, ...)
        rec = the stored record (estimate_fill), eligible = linked cart / done document,
        problem = why it can't fill (cart_fill_problem / document_fill_problem) or None.
    parse(view, action, body) -> (code, error) | (None, {job, choices, expect, chosen})
        action plan | estimate | apply | undo; the 409 / 400 rules of the fill routes.
    pill(state, at, pending_at, applied) -> not_filled | working | preview | applied | attention
"""

from __future__ import annotations

from datetime import datetime, timezone

ROUTES = {"plan": "plan", "estimate": "plan", "apply": "apply", "undo": "undo"}
PILLS = {"not_filled": "Not filled", "working": "Checking…", "preview": "Preview ready",
         "applied": "Applied", "attention": "Needs attention"}
STALE_S = 300
_PREVIEW = ("preview", "dry_run")
_ATTENTION = ("needs_estimate", "no_estimate", "attention", "refused", "needs_config", "failed")
REVIEW_NOTE = ("This page is out of date. Review the estimate again (Refresh), then press the "
               "button again.")
_UNSET = object()


def busy_note(noun):
    return f"Another action for this {noun} is still running. Wait a moment and try again."


def delete_busy(noun):
    return (f"Can't delete this {noun} while it is changing your estimate. Wait a minute, "
            "then try again.")


def delete_unresolved(noun):
    return (f"Can't delete this {noun} yet: a change it sent to FieldPulse isn't confirmed. "
            f"Press Check again first (this {noun} keeps the saved copy).")


def age_s(iso):
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds()
    except (TypeError, ValueError):
        return None


def fresh(iso):
    age = age_s(iso)
    return age is not None and age <= STALE_S


def pill(state, at=None, pending_at=None, applied=False):
    """not_filled | working | preview | applied | attention. `applied` = True ONLY for a write
    a real post-write check confirmed (applied.status "applied", F-126)."""
    if pending_at and fresh(pending_at):
        return "working"
    if state == "applying":
        return "working" if fresh(at) else "attention"
    if state in _PREVIEW:
        # A re-check after Apply (the change is still in FieldPulse, Undo still offered).
        return "applied" if applied and state == "preview" else "preview"
    if state == "applied":
        return "applied"
    if state in _ATTENTION:
        return "attention"
    return "not_filled"


def view(rec, eligible, problem, noun="cart"):
    from fieldpulse_sync import FILL_UNRESOLVED
    rec = rec if isinstance(rec, dict) else {}
    pending = rec.get("pending") if isinstance(rec.get("pending"), dict) else None
    busy = bool(pending and fresh(pending.get("at")))
    state = rec.get("state")
    applied = rec.get("applied") if isinstance(rec.get("applied"), dict) else None
    unresolved = bool(applied and applied.get("status") in FILL_UNRESOLVED)
    p = pill(state, rec.get("at"), pending.get("at") if pending else None,
             bool(applied and applied.get("status") == "applied"))
    if unresolved and p in ("preview", "applied"):
        p = "attention"             # an unconfirmed write is never hidden by a preview
    plan = rec.get("plan") if isinstance(rec.get("plan"), dict) else None
    eligible = bool(eligible)
    problem = problem if eligible else None
    working = busy or p == "working"
    can_apply = bool(eligible and not problem and not working and plan and state in
                     ("preview", "dry_run", "refused", "failed") and rec.get("preview_id")
                     and isinstance(rec.get("estimate"), dict) and not unresolved
                     and (plan.get("change_count") or plan.get("ambiguous")
                          or plan.get("matched")))
    # R3 (F-127/F-128): after_updated_at exists only after a read-back in the same job as the
    # app's own write; the worker also re-checks the estimate still has exactly that.
    can_undo = bool(eligible and not working and applied and applied.get("snapshot_id")
                    and applied.get("after_updated_at"))
    # No Undo possible for a write that isn't confirmed (or was edited since): fix it by hand,
    # with the lines' values from before the change shown.
    fix_by_hand = bool(applied and not can_undo and not working
                       and (unresolved or applied.get("edited_since")))
    return {
        "state": p, "label": PILLS[p], "raw_state": state,
        "message": rec.get("message"), "error": rec.get("error"), "mode": rec.get("mode"),
        # O3: a note shown before Apply (e.g. FieldPulse will set a commission recipient).
        "notice": rec.get("notice") if state in _PREVIEW else None,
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
        "can_check": bool(eligible and not problem and not working),
        "can_choose": bool(eligible and not working and state == "needs_estimate"),
        "can_apply": can_apply,
        "can_undo": can_undo,
        "fix_by_hand": fix_by_hand,
        # F-132: why Delete is refused right now (None = allowed).
        "delete_blocked": (delete_busy(noun) if working
                           else delete_unresolved(noun) if unresolved else None),
        "last": rec.get("last") if isinstance(rec.get("last"), dict) else None,
        "history": [h for h in rec.get("history") or [] if isinstance(h, dict)],
    }


def _body_str(body, key):
    v = body.get(key) if isinstance(body, dict) else None
    return v if isinstance(v, str) and 0 < len(v) <= 64 else None


def _body_int(body, key):
    v = body.get(key) if isinstance(body, dict) else None
    if isinstance(v, str) and v.strip().isdigit() and len(v.strip()) <= 18:
        v = int(v.strip())
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def choices(body, plan):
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


def parse(v, action, body, noun="cart"):
    """The fill routes' rules on a `view` -> (code, {"error"}) or (None, {job, choices,
    expect, chosen}); chosen = the picked estimate id for "estimate" (else _UNSET)."""
    if v["busy"]:
        return 409, {"error": busy_note(noun)}
    job, picks, expect, chosen = ROUTES.get(action), None, None, _UNSET
    if job is None:
        return 404, {"error": "Not found."}
    if action == "estimate":
        raw = body.get("estimate_id") if isinstance(body, dict) else None
        ids = {c.get("id") for c in v["candidates"]}
        if isinstance(raw, str) and raw.strip().isdigit():
            raw = int(raw.strip())
        if not v["can_choose"] or isinstance(raw, bool) or not isinstance(raw, int) \
                or raw not in ids:
            return 400, {"error": "Pick one of this customer's estimates."}
        chosen = raw
    elif action == "apply":
        if not v["can_apply"]:
            return 409, {"error": "Nothing to apply. Press Check again first."}
        # F-124: the Apply is bound to the preview + estimate on the user's screen; the
        # worker checks the same pair again under its leases before any write.
        expect = {"preview_id": _body_str(body, "preview_id"),
                  "estimate_id": _body_int(body, "estimate_id")}
        if expect["preview_id"] != v["preview_id"] or \
                expect["estimate_id"] != (v["estimate"] or {}).get("id"):
            return 409, {"error": REVIEW_NOTE}
        picks, err = choices(body, v["plan"])
        if err:
            return 400, {"error": err}
    elif action == "undo":
        if not v["can_undo"]:
            return 409, {"error": "Nothing to undo."}
        expect = {"estimate_id": _body_int(body, "estimate_id"),
                  "snapshot_id": _body_int(body, "snapshot_id")}
        applied = v["applied"] or {}
        if expect["estimate_id"] != applied.get("estimate_id") or \
                expect["snapshot_id"] != applied.get("snapshot_id"):
            return 409, {"error": REVIEW_NOTE}
    return None, {"job": job, "choices": picks, "expect": expect, "chosen": chosen}
