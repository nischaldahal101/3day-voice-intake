"""Stage E6: fill Mike's EXISTING FieldPulse estimate from vendor products (pure, no I/O).

Mike builds every estimate from one of his templates. Each template line is a component with
a fixed pricebook `item_id` and a fill-in-the-blank description ("Brand-\\nColor-\\n..."). A
vendor cart (Ferguson today; any vendor that gives the same product dicts later) must fill
in HIS lines, never add lines, and never touch the price the customer accepted.

Entry points (all pure; FieldPulse JSON in, plain dicts out):

    unwrap(payload)                          {"error":false,"response":{...}} -> the record dict
    page_items(payload)                      one GET /estimates page -> list of estimate dicts
    pick_target(estimates, customer_id, chosen_id=None)
        -> {"state": "target"|"choose"|"none", "target_id", "candidates": [summary...], "chosen"}
    summary(estimate)                        {id, title, status_id, status, total, created_at, updated_at}
    fingerprint(estimate)                    the estimate's `updated_at` (string) or None
    build_plan(estimate, products, choices=None)
        -> {"estimate_id", "fingerprint", "matched": [...], "ambiguous": [...],
            "not_on_estimate": [...], "skipped": [...], "change_count"}
        raises ValueError for invalid `choices` (a readable sentence)
    build_put_body(estimate, plan=None)      the full PUT /estimates/<id> body: the GET with
                                             ONLY the planned description / unit_cost changes
                                             (raises ValueError when the GET can't be put back)
    check_unchanged(before, after)           [] or the differences that must never happen
                                             (total, subtotal, status, accept date, line count,
                                             group fields, every component unit_price +
                                             quantity + identity: item_id, title, pricing
                                             method, sku, taxable, type)
    bodies_match(a, b)                       two PUT bodies equal (numbers compared as numbers)

Product (input) = {ref, item_type, room, brand, model, finish, quantity (int|None),
unit_price (Decimal|None), source}. `ref` is the caller's stable id for the product.

Rules (Mike, 2026-11-22):
  - Match a product to a component by pricebook item id (TYPE_ITEM_IDS, from his templates),
    else by keywords in the component title (only components whose item id no mapped type
    owns, so "Tub" can never land on the "Tub/Shower Fixtures and Valve" line). Several
    candidates -> narrowed by room (Bathroom / Kitchen in the component or line title).
  - Exactly one candidate -> matched. Several -> ambiguous (the user picks or skips). None ->
    not_on_estimate (never added). Two products on one line -> both ambiguous (no silent
    merge). One candidate whose room clearly disagrees (a Kitchen product, only a
    "... - Bathroom" line) -> ambiguous too, so the user confirms.
  - Only `description` and `unit_cost` ("my price") of a matched component may change. Never
    quantity, unit_price, title, item_id or price_update_method. Quantity differs -> flag only.
    No product price -> cost untouched + flag.
  - Description: an empty / labels-only template text is replaced by
    "Brand- <brand>\\nModel- <model>\\nColor- <finish or Not listed>"; a description that is
    exactly an earlier block of ours is replaced too; any other text (Mike's) is KEPT and the
    block appended, flagged.

Flag, don't fabricate: a missing brand / model / finish is written as "Not listed".
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

# --- FieldPulse estimate statuses (workflow 327306; docs/FIELDPULSE_API.md) ---------------
DRAFT_STATUS = 1793986
PRESENTED_STATUS = 1793987          # most common on template estimates; likely "presented"
SENT_STATUS = 1793988
ACCEPTED_STATUS = 1793989
OPEN_STATUSES = (DRAFT_STATUS, PRESENTED_STATUS, SENT_STATUS)
STATUS_LABELS = {DRAFT_STATUS: "Draft", PRESENTED_STATUS: "Open", SENT_STATUS: "Sent",
                 ACCEPTED_STATUS: "Accepted"}
MAX_CANDIDATES = 25

# --- Matching tables ---------------------------------------------------------------------
# Product type -> pricebook item ids on Mike's 2026 templates (docs, read 2026-11-22). The
# first block is ferguson_cart.ITEM_TYPES; the last three are vendor-agnostic types for
# other vendors' products (Onyx), unused by Ferguson carts. Older templates ("Kitchen
# Template", "Hall Bath Template") use other item ids that the docs don't list: they are
# reached through the keyword fallback below.
TYPE_ITEM_IDS = {
    "Faucet": (8880612, 8880607),          # "Faucet - Bathroom", "Faucet - Kitchen"
    "Sink": (8880603,),                    # "Sink - Kitchen"
    "Shower System": (8880618,),           # "Tub/Shower Fixtures and Valve"
    "Shower Valve": (8880618,),
    "Showerhead": (8880618,),
    "Hand Shower": (8880618,),
    "Tub Filler": (8880618,),
    "Shower Base": (8880606,),             # "Onyx/Swan Shower w/base"
    "Niche": (8024740,),                   # "Niche"
    "Corner Seat": (8880558,),             # "Onyx Corner Seat / Accessories"
}
FINAL_ADJUSTMENT_ITEM_ID = 7821973         # "Final Price Adjustment": never a product line
_MAPPED_IDS = frozenset(i for ids in TYPE_ITEM_IDS.values() for i in ids)

# Keyword fallback: (words that must appear in the component title, words that must not).
TYPE_KEYWORDS = {
    "Faucet": (("faucet",), ()),
    "Toilet": (("toilet",), ("seat",)),
    "Toilet Seat": (("toilet seat",), ()),
    "Sink": (("sink",), ()),
    "Vanity": (("vanity",), ("top", "light", "mirror")),
    "Vanity Top": (("vanity top",), ()),
    "Countertops": (("countertop", "countertops"), ()),
    "Mirror": (("mirror",), ()),
    "Medicine Cabinet": (("medicine cabinet",), ()),
    "Shower Door": (("shower door", "glass door", "shower glass"), ()),
    "Shower System": (("shower system", "valve", "fixtures"), ()),
    "Shower Valve": (("valve",), ()),
    "Showerhead": (("showerhead", "shower head"), ()),
    "Hand Shower": (("hand shower", "handshower"), ()),
    "Tub": (("tub", "bathtub"), ("shower", "valve", "filler", "fixtures")),
    "Tub Filler": (("tub filler",), ()),
    "Drain": (("drain",), ()),
    "Lighting": (("light", "lights", "lighting"), ()),
    "Exhaust Fan": (("exhaust fan", "exhaust", "fan"), ()),
    "Cabinet Hardware": (("cabinet hardware", "hardware"), ()),
    "Grab Bar": (("grab bar", "grab bars"), ()),
    "Bath Accessory": (("bath accessory", "bath accessories"), ()),
    "Garbage Disposal": (("garbage disposal", "disposal"), ()),
    "Water Heater": (("water heater",), ()),
    "Range Hood": (("range hood", "hood"), ()),
    "Appliance": (("appliance", "appliances"), ()),
    "Tile": (("tile", "backsplash"), ()),
    "Shower Base": (("shower base", "base"), ()),
    "Niche": (("niche",), ()),
    "Corner Seat": (("corner seat", "seat"), ("toilet",)),
}

_KITCHEN_WORDS = frozenset(("kitchen",))
_BATH_WORDS = frozenset(("bath", "bathroom", "bathrooms", "shower", "tub", "powder", "ensuite",
                         "lav", "lavatory"))

# Words a blank template description is made of ("Brand-\nColor-\nHandles-",
# "Cabinet Line - \nColor - \nDoor Style - ", "brand model color finish notes").
_LABEL_WORDS = frozenset((
    "brand", "model", "color", "colour", "finish", "notes", "note", "handles", "handle",
    "hardware", "style", "door", "doors", "cabinet", "line", "size", "type", "sku", "series",
    "collection", "material", "glass", "trim", "grout", "pattern", "drawer", "drawers",
    "number", "no", "and", "or", "qty", "quantity", "part", "item",
))
_OUR_BLOCK = re.compile(r"Brand- [^\n]*\nModel- [^\n]*\nColor- [^\n]*")
NOT_LISTED = "Not listed"

# --- PUT body (docs "Write test on an ACCEPTED estimate", 2026-11-22) -----------------------
TOP_KEYS = ("customer_id", "job_id", "project_id", "title", "tax_rate", "status_id",
            "status_workflow_id", "notes", "internal_notes", "reference", "due_date",
            "commission_recipient_id", "commission_type", "commission_percent")
LINE_KEYS = ("line_number", "line_type", "line_title", "line_description", "line_quantity",
             "line_price_visibility", "line_visibility", "group_number", "is_optional",
             "is_selected")
COMPONENT_KEYS = ("item_id", "title", "description", "sku", "quantity", "unit_price",
                  "unit_cost", "taxable", "price_update_method", "type", "unit_measure",
                  "automatic_markup_percentage", "is_hidden", "tax_rate")


# --- small helpers --------------------------------------------------------------------------

def _int(value):
    """A positive int from an int or digit string, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    s = str(value).strip()
    return int(s) if re.fullmatch(r"[0-9]{1,18}", s) and int(s) > 0 else None


def _dec(value):
    """A number as Decimal for comparing (100 == "100.00"); anything else as a string."""
    if isinstance(value, bool) or value is None:
        return value
    try:
        d = Decimal(str(value).strip())
        return d.normalize() if d.is_finite() else str(value)
    except (InvalidOperation, ValueError):
        return str(value)


def _money(value):
    """A unit cost / price as a 2-decimal string, or None."""
    d = _dec(value)
    if not isinstance(d, Decimal):
        return None
    return str(d.quantize(Decimal("0.01")))


def _norm(text):
    return " ".join(re.sub(r"[^0-9a-z]+", " ", str(text or "").casefold()).split())


def _has(text_norm, phrase):
    return f" {phrase} " in f" {text_norm} "


def _kind(text):
    words = set(_norm(text).split())
    if words & _KITCHEN_WORDS:
        return "kitchen"
    if words & _BATH_WORDS:
        return "bathroom"
    return None


def _lines(estimate):
    lines = estimate.get("line_items") if isinstance(estimate, dict) else None
    return [ln for ln in lines if isinstance(ln, dict)] if isinstance(lines, list) else []


def _components(line):
    comps = line.get("line_components")
    if comps is None:
        comps = line.get("components")
    return [c for c in comps if isinstance(c, dict)] if isinstance(comps, list) else []


# --- reading FieldPulse JSON -------------------------------------------------------------------

def unwrap(payload):
    """The record inside FieldPulse's wrapper, or None."""
    if not isinstance(payload, dict) or payload.get("error") not in (None, False):
        return None
    for holder in (payload.get("response"), payload.get("data"), payload):
        if isinstance(holder, dict) and _int(holder.get("id")):
            return holder
    return None


def page_items(payload):
    """One GET /estimates page -> its estimate dicts; None when the shape isn't a list page."""
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict) and payload.get("error") in (None, False):
        items = next((payload[k] for k in ("response", "data", "items")
                      if isinstance(payload.get(k), list)), None)
    else:
        items = None
    if items is None:
        return None
    return [e for e in items if isinstance(e, dict)]


def fingerprint(estimate):
    v = estimate.get("updated_at") if isinstance(estimate, dict) else None
    return None if v in (None, "") else str(v)


def status_label(status_id):
    sid = _int(status_id)
    return STATUS_LABELS.get(sid) or (f"Status {sid}" if sid else "Unknown")


def summary(estimate):
    e = estimate if isinstance(estimate, dict) else {}
    return {"id": _int(e.get("id")), "title": e.get("title"),
            "status_id": _int(e.get("status_id")), "status": status_label(e.get("status_id")),
            "total": _money(e.get("total")), "created_at": e.get("created_at"),
            "updated_at": fingerprint(e)}


def pick_target(estimates, customer_id, chosen_id=None):
    """Mike's rule: exactly one ACCEPTED estimate -> it; else (none accepted) exactly one
    draft/open/sent -> it; else the user picks (`chosen_id`, honoured only while it is one
    of this customer's live estimates and the rule itself found no single target). Deleted
    and template estimates never count. The customer filter is applied HERE (FieldPulse
    ignores `customer_id` on GET /estimates)."""
    cid = _int(customer_id)
    mine, seen = [], set()
    for e in estimates or []:
        if not isinstance(e, dict):
            continue
        eid = _int(e.get("id"))
        if (eid is None or eid in seen or cid is None or _int(e.get("customer_id")) != cid
                or e.get("deleted_at") not in (None, "", False) or e.get("is_template")):
            continue
        seen.add(eid)
        mine.append(e)
    mine.sort(key=lambda e: (str(e.get("created_at") or ""), _int(e.get("id"))), reverse=True)
    candidates = [summary(e) for e in mine[:MAX_CANDIDATES]]
    accepted = [e for e in mine if _int(e.get("status_id")) == ACCEPTED_STATUS]
    target = None
    if len(accepted) == 1:
        target = accepted[0]
    elif not accepted:
        open_ = [e for e in mine if _int(e.get("status_id")) in OPEN_STATUSES]
        if len(open_) == 1:
            target = open_[0]
    chosen = False
    if target is None and _int(chosen_id) in seen:
        target = next(e for e in mine if _int(e.get("id")) == _int(chosen_id))
        chosen = True
    if target is not None:
        return {"state": "target", "target_id": _int(target["id"]), "candidates": candidates,
                "chosen": chosen}
    return {"state": "none" if not mine else "choose", "target_id": None,
            "candidates": candidates, "chosen": False}


# --- plan ----------------------------------------------------------------------------------------

def _all_components(estimate):
    out = []
    for li, line in enumerate(_lines(estimate)):
        for ci, comp in enumerate(_components(line)):
            out.append({"key": f"{li}.{ci}", "line_index": li, "component_index": ci,
                        "item_id": _int(comp.get("item_id")), "title": comp.get("title") or "",
                        "line_title": line.get("line_title") or "",
                        "description": comp.get("description") or "",
                        "unit_cost": comp.get("unit_cost"), "quantity": comp.get("quantity")})
    return out


def _product(p):
    p = p if isinstance(p, dict) else {}
    price = p.get("unit_price")
    if not (isinstance(price, Decimal) and price.is_finite() and price >= 0):
        price = None
    qty = p.get("quantity")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        qty = None

    def text(k):
        v = p.get(k)
        return " ".join(v.split()) if isinstance(v, str) and v.strip() else None
    return {"ref": str(p.get("ref") or ""), "item_type": text("item_type"),
            "room": text("room"), "brand": text("brand"), "model": text("model"),
            "finish": text("finish"), "quantity": qty, "unit_price": price,
            "source": text("source")}


def _product_view(p):
    name = " ".join(x for x in (p["brand"], p["model"]) if x) or NOT_LISTED
    return {"ref": p["ref"], "name": name, "item_type": p["item_type"], "room": p["room"],
            "brand": p["brand"], "model": p["model"], "finish": p["finish"],
            "quantity": p["quantity"], "unit_price": _money(p["unit_price"])}


def _candidate_view(c):
    return {"key": c["key"], "title": c["title"], "line_title": c["line_title"],
            "item_id": c["item_id"]}


def _candidates(p, comps):
    """-> (candidates, reason_if_none)."""
    t = p["item_type"]
    if not t:
        return [], "The product type couldn't be identified."
    usable = [c for c in comps if c["item_id"] != FINAL_ADJUSTMENT_ITEM_ID]
    ids = TYPE_ITEM_IDS.get(t, ())
    found = [c for c in usable if c["item_id"] in ids]
    if not found and t in TYPE_KEYWORDS:
        need, avoid = TYPE_KEYWORDS[t]
        for c in usable:
            if c["item_id"] in _MAPPED_IDS:
                continue
            title = _norm(c["title"])
            if any(_has(title, w) for w in need) and not any(_has(title, w) for w in avoid):
                found.append(c)
    if not found:
        return [], f"No {t} line on this estimate."
    return found, None


def _narrow(p, found):
    """-> (candidates, conflict). Room narrowing among several; a single candidate whose room
    disagrees is a conflict (the user confirms)."""
    want = _kind(p["room"])
    if want is None:
        return found, False
    kinds = [(c, _kind(c["title"]) or _kind(c["line_title"])) for c in found]
    if len(found) == 1:
        k = kinds[0][1]
        return found, bool(k and k != want)
    same = [c for c, k in kinds if k == want]
    return (same or found), False


def is_blank_template(text):
    """True when a description is empty or only fill-in labels (no real words of Mike's):
    every line, without its trailing "-" / ":", is made only of _LABEL_WORDS."""
    t = str(text or "").replace("\r\n", "\n").strip()
    if not t:
        return True
    for raw in t.split("\n"):
        line = re.sub(r"[\s\-:\u2013\u2014]+$", "", raw.strip())
        if not line:
            continue
        words = [w.strip("#.") for w in re.split(r"[\s,/&]+", line.casefold())]
        if not all(w in _LABEL_WORDS for w in words if w):
            return False
    return True


def filled_block(p):
    return (f"Brand- {p['brand'] or NOT_LISTED}\nModel- {p['model'] or NOT_LISTED}\n"
            f"Color- {p['finish'] or NOT_LISTED}")


def _new_description(old, p):
    """-> (new description, flag or None)."""
    block = filled_block(p)
    text = str(old or "").replace("\r\n", "\n")
    if block in text:
        return old if old is not None else "", "already_filled"
    if is_blank_template(text) or _OUR_BLOCK.fullmatch(text.strip()):
        return block, None
    return text.rstrip() + "\n\n" + block, "kept_text"


def _change(p, comp):
    flags = []
    new_desc, dflag = _new_description(comp["description"], p)
    if dflag:
        flags.append(dflag)
    old_cost = _money(comp["unit_cost"])
    if p["unit_price"] is None:
        new_cost = old_cost
        flags.append("no_price")
    else:
        new_cost = str(p["unit_price"].quantize(Decimal("0.01")))
    comp_qty = _dec(comp["quantity"])
    if p["quantity"] is not None and comp_qty != _dec(p["quantity"]):
        flags.append("quantity_differs")
    cost_changes = p["unit_price"] is not None and _dec(new_cost) != _dec(comp["unit_cost"])
    desc_changes = new_desc != (comp["description"] or "")
    return {"key": comp["key"], "line_index": comp["line_index"],
            "component_index": comp["component_index"], "item_id": comp["item_id"],
            "title": comp["title"], "line_title": comp["line_title"],
            "old_description": comp["description"], "new_description": new_desc,
            "old_unit_cost": old_cost, "new_unit_cost": new_cost if cost_changes else old_cost,
            "line_quantity": comp["quantity"], "product_quantity": p["quantity"],
            "description_changes": desc_changes, "cost_changes": cost_changes,
            "changes": desc_changes or cost_changes, "flags": flags,
            "product": _product_view(p)}


def build_plan(estimate, products, choices=None):
    """The preview: which product fills which line, and how. `choices` = {ref: key | "skip"}
    for products that are ambiguous without choices (anything else -> ValueError)."""
    comps = _all_components(estimate)
    by_key = {c["key"]: c for c in comps}
    prods = [_product(p) for p in products or []]
    entries = []
    for p in prods:
        found, why = _candidates(p, comps)
        if not found:
            entries.append({"p": p, "status": "not_on_estimate", "reason": why, "cands": []})
            continue
        found, conflict = _narrow(p, found)
        if len(found) == 1 and not conflict:
            entries.append({"p": p, "status": "matched", "key": found[0]["key"], "cands": found})
        elif conflict:
            entries.append({"p": p, "status": "ambiguous", "cands": found,
                            "reason": f"The only {p['item_type']} line is for another room. "
                                      "Pick it to use it anyway, or skip."})
        else:
            entries.append({"p": p, "status": "ambiguous", "cands": found,
                            "reason": f"More than one {p['item_type']} line on this estimate."})
    # Two products on one line: both ambiguous (never a silent merge).
    counts = {}
    for e in entries:
        if e["status"] == "matched":
            counts[e["key"]] = counts.get(e["key"], 0) + 1
    for e in entries:
        if e["status"] == "matched" and counts[e["key"]] > 1:
            e.update(status="ambiguous",
                     reason="More than one product from this cart matches this line. "
                            "Pick which one fills it, skip the others.")
    # The user's picks, only for products that are ambiguous.
    choices = choices if isinstance(choices, dict) else {}
    by_ref = {e["p"]["ref"]: e for e in entries}
    for ref, pick in choices.items():
        e = by_ref.get(str(ref))
        if e is None or e["status"] != "ambiguous":
            raise ValueError("A line choice was made for a product that doesn't need one. "
                             "Check the estimate again.")
        if pick == "skip":
            e.update(status="skipped", reason="Skipped by you.")
        elif pick in {c["key"] for c in e["cands"]}:
            e.update(status="matched", key=pick, chosen=True)
        else:
            raise ValueError("A chosen line isn't one of the choices any more. "
                             "Check the estimate again.")
    taken = {}
    for e in entries:
        if e["status"] == "matched":
            if e["key"] in taken and choices:
                raise ValueError("Two products can't fill the same line. Pick a different "
                                 "line or Skip one of them.")
            taken[e["key"]] = e
    plan = {"estimate_id": _int((estimate or {}).get("id")), "fingerprint": fingerprint(estimate),
            "matched": [], "ambiguous": [], "not_on_estimate": [], "skipped": []}
    for e in entries:
        view = _product_view(e["p"])
        if e["status"] == "matched":
            ch = _change(e["p"], by_key[e["key"]])
            ch["chosen"] = bool(e.get("chosen"))
            plan["matched"].append(ch)
        elif e["status"] == "ambiguous":
            plan["ambiguous"].append({"product": view, "reason": e["reason"],
                                      "candidates": [_candidate_view(c) for c in e["cands"]]})
        else:
            plan[e["status"]].append({"product": view, "reason": e["reason"]})
    plan["change_count"] = sum(1 for m in plan["matched"] if m["changes"])
    return plan


# --- PUT body ---------------------------------------------------------------------------------------

_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d")


def _epoch(value):
    """due_date: the GET gives a string like '2026-12-22 14:00:00' (UTC; verified on AITEST
    2026-11-22: its epoch PUT back reads back as the same string), the PUT needs an integer
    (epoch seconds). Accepted: an int, a numeric string, '%Y-%m-%d %H:%M:%S' or '%Y-%m-%d'
    (read as UTC). None for empty (the key is then omitted). Anything else -> ValueError
    (never a guessed date)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("The estimate's due date couldn't be read.")
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if re.fullmatch(r"[0-9]{1,12}(\.0+)?", s):
        return int(s.split(".")[0])
    for fmt in _DATE_FORMATS:
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    raise ValueError("The estimate's due date couldn't be read.")


def build_put_body(estimate, plan=None):
    """The full-body PUT for this estimate: every field we know FieldPulse keeps (TOP_KEYS,
    LINE_KEYS, COMPONENT_KEYS) exactly as the GET gave it, due_date as an integer, component
    `id` = its pricebook item id; then ONLY each planned component's description / unit_cost.
    Keys the GET doesn't have are not sent. Raises ValueError (readable) when the estimate
    can't be put back safely, or the plan doesn't fit this estimate."""
    if not isinstance(estimate, dict):
        raise ValueError("The estimate couldn't be read.")
    body = {k: estimate[k] for k in TOP_KEYS if k in estimate}
    if "tax_rate" not in body or body["tax_rate"] in (None, ""):
        raise ValueError("The estimate has no tax rate.")
    if "due_date" in body:
        due = _epoch(body.pop("due_date"))
        if due is not None:                 # null / empty -> omitted
            body["due_date"] = due
    lines = []
    for line in _lines(estimate):
        out = {k: line[k] for k in LINE_KEYS if k in line}
        comps = []
        for comp in _components(line):
            item_id = _int(comp.get("item_id"))
            if item_id is None:
                raise ValueError("A line on the estimate has no item.")
            comps.append({"id": item_id, **{k: comp[k] for k in COMPONENT_KEYS if k in comp},
                          "item_id": item_id})
        out["line_components"] = comps
        lines.append(out)
    body["line_items"] = lines
    for ch in (plan or {}).get("matched") or []:
        if not ch.get("changes"):
            continue
        li, ci = ch["line_index"], ch["component_index"]
        try:
            comp = lines[li]["line_components"][ci]
        except (IndexError, KeyError, TypeError):
            raise ValueError("The estimate doesn't match the preview.") from None
        if comp["item_id"] != ch["item_id"] or (comp.get("description") or "") != (
                ch["old_description"] or ""):
            raise ValueError("The estimate doesn't match the preview.")
        if ch.get("description_changes"):
            comp["description"] = ch["new_description"]
        if ch.get("cost_changes"):
            comp["unit_cost"] = float(Decimal(ch["new_unit_cost"]))
    return body


# --- after-write checks -------------------------------------------------------------------------------

_LINE_CHECKED = (("line_quantity", "group quantity"), ("line_title", "group title"),
                 ("line_type", "group type"), ("group_number", "group number"),
                 ("line_visibility", "visibility"), ("line_price_visibility", "price visibility"))
# F-133: what an item IS (never changed by a fill). The row `id` is not compared: FieldPulse
# makes new row ids on a PUT; item_id is the pricebook item.
_COMPONENT_CHECKED = (("item_id", "pricebook item"), ("title", "title"),
                      ("price_update_method", "pricing method"), ("sku", "SKU"),
                      ("taxable", "taxable"), ("type", "item type"))


def _field(value):
    """One line field for comparing: None == "", text trimmed, numbers as numbers."""
    if value is None:
        return ""
    return _canon(_text(value) if isinstance(value, str) else value)


def check_unchanged(before, after):
    """What must be identical after our PUT: total, subtotal, status_id, estimate_accept_at,
    the number of lines (and components per line), every line's quantity, title, type,
    group number, visibility and price visibility, and every component's unit_price,
    quantity, item_id, title, price_update_method, sku, taxable and type (F-133).
    Returns readable differences ([] = all unchanged)."""
    if not isinstance(after, dict):
        return ["The estimate couldn't be read back."]
    diffs = []
    for k, label in (("total", "Total"), ("subtotal", "Subtotal"), ("status_id", "Status"),
                     ("estimate_accept_at", "Accepted date")):
        if _dec(before.get(k)) != _dec(after.get(k)):
            diffs.append(f"{label} changed from {before.get(k)} to {after.get(k)}.")
    b_lines, a_lines = _lines(before), _lines(after)
    if len(b_lines) != len(a_lines):
        diffs.append(f"Line count changed from {len(b_lines)} to {len(a_lines)}.")
        return diffs
    for li, (bl, al) in enumerate(zip(b_lines, a_lines)):
        name = bl.get("line_title") or f"Line {li + 1}"
        for k, label in _LINE_CHECKED:          # F-129: the group fields too
            if _field(bl.get(k)) != _field(al.get(k)):
                diffs.append(f"{name}: {label} changed from {bl.get(k)} to {al.get(k)}.")
        bc, ac = _components(bl), _components(al)
        if len(bc) != len(ac):
            diffs.append(f"Line {li + 1}: item count changed from {len(bc)} to {len(ac)}.")
            continue
        for ci, (b, a) in enumerate(zip(bc, ac)):
            for k, label in (("unit_price", "price"), ("quantity", "quantity")):
                if _dec(b.get(k)) != _dec(a.get(k)):
                    diffs.append(f"{b.get('title') or 'An item'}: {label} changed from "
                                 f"{b.get(k)} to {a.get(k)}.")
            for k, label in _COMPONENT_CHECKED:
                if _field(b.get(k)) != _field(a.get(k)):
                    diffs.append(f"{b.get('title') or 'An item'}: {label} changed from "
                                 f"{b.get(k)} to {a.get(k)}.")
    return diffs


def _canon(value):
    if isinstance(value, dict):
        return {k: _canon(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canon(v) for v in value]
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return _dec(value)
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", value.strip()):
        return _dec(value)
    return value


def bodies_match(a, b):
    """Two PUT bodies equal, numbers compared as numbers ("100.00" == 100)."""
    return _canon(a) == _canon(b)


def _text(value):
    """Line text for comparing: None == "", Windows line ends and outer spaces ignored."""
    return str(value if value is not None else "").replace("\r\n", "\n").strip()


def verify_write(before, body, after):
    """The ONE strict check after every write (Apply, automatic restore, Undo): `after` (the
    estimate read back) must keep `before`'s total, subtotal, status, accepted date, line
    count, item counts, every unit_price + quantity and every item's identity (item_id,
    title, pricing method, sku, taxable, type) (check_unchanged), AND every
    component's description and unit_cost must be exactly what `body` (the PUT we sent)
    says. For a restore / Undo, before = the saved copy and body = its PUT body, so this
    is "equal to the snapshot". Returns readable differences ([] = verified)."""
    diffs = check_unchanged(before, after)
    if not isinstance(after, dict):
        return diffs
    want, got = _lines(body), _lines(after)
    if len(want) != len(got):
        if not any(d.startswith("Line count") for d in diffs):
            diffs.append(f"Line count is {len(got)}, expected {len(want)}.")
        return diffs
    for li, (wl, gl) in enumerate(zip(want, got)):
        wc, gc = _components(wl), _components(gl)
        if len(wc) != len(gc):
            if not any(d.startswith(f"Line {li + 1}: item count") for d in diffs):
                diffs.append(f"Line {li + 1}: item count is {len(gc)}, expected {len(wc)}.")
            continue
        for w, g in zip(wc, gc):
            name = w.get("title") or g.get("title") or f"An item on line {li + 1}"
            if _text(w.get("description")) != _text(g.get("description")):
                diffs.append(f"{name}: line text is not what was sent.")
            if _dec(w.get("unit_cost")) != _dec(g.get("unit_cost")):
                diffs.append(f"{name}: my price is {g.get('unit_cost')}, expected "
                             f"{w.get('unit_cost')}.")
    return diffs


def restore_diffs(saved, after):
    """Is `after` (read back) the saved copy again? verify_write against the saved copy's PUT
    body PLUS every other field of that body (notes, reference, commission, every line and
    component field). Used after the automatic restore, after Undo and by Check again.
    Returns readable differences ([] = it is the saved copy). ValueError when the saved
    copy can't be turned into a PUT body."""
    body = build_put_body(saved)
    diffs = verify_write(saved, body, after)
    if not isinstance(after, dict):
        return diffs
    try:
        back = build_put_body(after)
    except ValueError:
        return diffs + ["The estimate read back couldn't be compared field by field."]
    for k in body:
        if k != "line_items" and not bodies_match(back.get(k), body.get(k)):
            diffs.append(f"{k} is {back.get(k)!r}, the saved copy has {body.get(k)!r}.")
    if not diffs and not bodies_match(back, body):
        diffs.append("Other line fields differ from the saved copy.")
    return diffs
