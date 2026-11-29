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
    picks_to_remember(plan)                  {memory_key: item_id} of the user's picks in a plan
    memory_key(brand, model)                 the per-user line-memory key ("brand|model",
                                             normalized) or None (no model)
    build_plan(estimate, products, choices=None, remembered=None)
        -> {"estimate_id", "fingerprint", "matched": [...], "ambiguous": [...],
            "not_on_estimate": [...], "skipped": [...], "lines": [...], "memory": {...},
            "change_count"}
        raises ValueError for invalid `choices` (a readable sentence)
    build_put_body(estimate, plan=None)      the full PUT /estimates/<id> body: the GET with
                                             ONLY the planned description / unit_cost changes
                                             (raises ValueError when the GET can't be put back)
    check_unchanged(before, after)           [] or the differences that must never happen
                                             (total, subtotal, status, accept date, line count,
                                             group fields, every component unit_price +
                                             quantity + identity: item_id, title, pricing
                                             method, sku, taxable, type)
    bodies_match(a, b, key=None)             two PUT bodies equal (number fields as numbers, text exact)

Product (input) = {ref, item_type, room, brand, model, finish, quantity (int|None),
unit_price (Decimal|None), source}. `ref` is the caller's stable id for the product.

Rules (Mike, 2026-11-22):
  - Match a product to a component by pricebook item id (TYPE_ITEM_IDS, from his templates),
    else by keywords in the component title (only components whose item id no mapped type
    owns, so "Tub" can never land on the "Tub/Shower Fixtures and Valve" line). Several
    candidates -> narrowed by room (Bathroom / Kitchen in the component or line title).
  - Exactly one candidate -> matched. Several -> ambiguous (the user picks or skips). None
    (type unknown, or no line of that type) -> ambiguous too, with no suggestion: the user may
    put it on any line or leave it out (E6b, 2026-11-23). Two products on one line -> both
    ambiguous (no silent merge). One candidate whose room clearly disagrees (a Kitchen
    product, only a "... - Bathroom" line) -> ambiguous too, so the user confirms.
    not_on_estimate only when the estimate has no fillable line at all (never added).
  - "Which line?" offers EVERY fillable component (plan["lines"], all but the Final Price
    Adjustment); a product's own candidates are shown first as suggestions. A pick is
    valid when it is one of plan["lines"] and no other product fills that line. A MATCHED
    product takes a pick too (move to another line, freeing its own, or "skip"); a pick is
    "chosen" = a user pick for the line memory.
  - E6b memory: `remembered` = {memory_key: item_id} of this user's earlier VERIFIED picks.
    A product whose remembered item id is on the estimate goes to that line BEFORE its type
    (flag "remembered" = "Placed like last time"; room narrowing as usual). The map used is
    stored in plan["memory"] so an Apply rebuilds exactly the plan the user saw.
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

# O2 (2026-11-28): Mike's form labels on the "Onyx/Swan Shower w/base" line (8880606), in his
# order. A vendor product may bring its own fill text (`block`, e.g. onyx_order.fill_products:
# these labels with the PDF's values, or the "Onyx accessories:" list). F-140 / F-142: the FORMAT
# of a text is never proof it is ours, and the app keeps no ownership record. For a vendor block:
# EXACT labels and EXACT template prompts only (F-143/F-144; no word lists for vendor text) -> replaced; text already containing (e.g. equal to)
# the block we'd write now -> unchanged (no-op); anything else -> kept + our block appended
# (kept_text, the E6 rule). Trade-off: re-applying a changed PDF to a line filled earlier
# appends a second block (shown as kept_text in the preview; tidy by hand or Undo).
# Carts keep HEAD's rule exactly (incl. its Ferguson Brand/Model/Color block replacement).
SHOWER_LABELS = ("Base Size", "Base Height", "Base Color", "Drain", "Wall Style", "Wall Height",
                 "Wall Color")
# F-143: his ONE prompt template (read from his real estimates, 2026-11-28) is
#   "Base Size- L x W\nBase Height- Low, Mid, High\nBase Color-\nDrain- LH, RH, center\n
#    Wall Style-\nWall Height-\nWall Color-".
# Exact template prompts only, per label (case-insensitive, whitespace collapsed, spaces around
# "x" and "," ignored). Anything else after a label is a real answer ("Drain- LH", "Drain-
# Left/rear", "Base Height- Low, Mid", "Base Size- 60x36") -> kept + appended (kept_text).
_TEMPLATE_PROMPTS = {"base size": "lxw", "base height": "low,mid,high", "drain": "lh,rh,center"}
# F-144: a vendor segment is blank ONLY when it is exactly one of these labels (his current form +
# the older "Walls ..." form; case / spaces normalised, trailing "-" / ":" / dash stripped) or a
# label + its exact template prompt. No word lists: "No wall trim" is Mike's note, not a label.
# Carts keep HEAD's _LABEL_WORDS rule exactly.
_OLD_SHOWER_LABELS = ("Walls Style", "Walls Color", "Walls Height")
_VENDOR_LABELS = frozenset(k.casefold() for k in SHOWER_LABELS + _OLD_SHOWER_LABELS)
_FORM_LABEL = re.compile(r"(?i)(?=\b(?:" + "|".join(re.escape(k) for k in
                                                   SHOWER_LABELS + _OLD_SHOWER_LABELS)
                         + r")\s*[-:\u2013\u2014])")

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
    # F-141: never cut here (the vendor module sizes its text; a cut would drop items while
    # their cost stays); a product that can't be written carries `hold` instead.
    block = p.get("block")
    block = block.replace("\r\n", "\n").strip() if isinstance(block, str) else None
    return {"ref": str(p.get("ref") or ""), "item_type": text("item_type"),
            "room": text("room"), "brand": text("brand"), "model": text("model"),
            "finish": text("finish"), "quantity": qty, "unit_price": price,
            "source": text("source"),
            # O2 (vendor documents only; a Ferguson cart has none of these): its own name,
            # fill text and the reason a missing price was left alone.
            "title": text("title"), "block": block or None,
            "price_note": (text("price_note") or "")[:300] or None,
            "hold": (text("hold") or "")[:300] or None}


def _product_view(p):
    name = p.get("title") or " ".join(x for x in (p["brand"], p["model"]) if x) or NOT_LISTED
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


def _squash(text):
    t = " ".join(str(text or "").casefold().split())
    return re.sub(r"\s*([x,])\s*", r"\1", t)


def _template_prompt(label, value):
    """F-143: True only for Mike's exact template prompt after this label."""
    want = _TEMPLATE_PROMPTS.get(" ".join(label.casefold().split()))
    return want is not None and _squash(value) == want


def _labels_only(segment, prompts=True):
    line = re.sub(r"[\s\-:\u2013\u2014]+$", "", segment.strip())
    if not line:
        return True
    if not prompts:                 # carts: HEAD's rule, unchanged
        words = [w.strip("#.") for w in re.split(r"[\s,/&]+", line.casefold())]
        return all(w in _LABEL_WORDS for w in words if w)
    # F-144: exactly one known label ...
    if " ".join(line.casefold().split()) in _VENDOR_LABELS:
        return True
    # ... or "Base Size- L x W", "Base Height- Low, Mid, High", "Drain- LH, RH, center": exact only.
    m = re.match(r"(?i)\s*(" + "|".join(re.escape(k) for k in SHOWER_LABELS)
                 + r")\s*[-:\u2013\u2014]\s*(.*)\Z", segment.strip(), re.S)
    return bool(m and _template_prompt(m.group(1), m.group(2)))


def is_blank_template(text, prompts=True):
    """True when a description is empty or only fill-in labels (no real words of Mike's):
    every line, without its trailing "-" / ":", is made only of _LABEL_WORDS (prompts=False,
    the E6 rule: Ferguson carts keep HEAD's behavior exactly). Vendor blocks (prompts=True,
    O2): exact labels and exact prompts only, no word lists (F-143/F-144): every segment is
    empty, exactly one of _VENDOR_LABELS, or a shower label + its EXACT template prompt
    ("Base Size- L x W", "Base Height- Low, Mid, High", "Drain- LH, RH, center"); several
    labels on one line are split first (_FORM_LABEL)."""
    t = str(text or "").replace("\r\n", "\n").strip()
    if not t:
        return True
    for raw in t.split("\n"):
        parts = ([p for p in _FORM_LABEL.split(raw) if p.strip()] or [raw]) if prompts else [raw]
        if not all(_labels_only(p, prompts) for p in parts):
            return False
    return True


def filled_block(p):
    if p.get("block"):            # O2: the vendor's own fill text (onyx_order.fill_products)
        return p["block"]
    return (f"Brand- {p['brand'] or NOT_LISTED}\nModel- {p['model'] or NOT_LISTED}\n"
            f"Color- {p['finish'] or NOT_LISTED}")


def _norm_text(text):
    return "\n".join(line.rstrip() for line in str(text or "").replace("\r\n", "\n").strip()
                     .split("\n"))


def _new_description(old, p):
    """-> (new description, flag or None)."""
    block = filled_block(p)
    text = str(old or "").replace("\r\n", "\n")
    vendor = bool(p.get("block"))
    if block in text or (vendor and _norm_text(block) in _norm_text(text)):
        return old if old is not None else "", "already_filled"        # no-op: nothing lost
    if vendor:
        # O2 (F-142): no ownership record; only blank / labels / prompts are replaced.
        if is_blank_template(text, prompts=True):
            return block, None
        return text.rstrip() + "\n\n" + block, "kept_text"
    if is_blank_template(text, prompts=False) or _OUR_BLOCK.fullmatch(text.strip()):
        return block, None
    return text.rstrip() + "\n\n" + block, "kept_text"


def _change(p, comp):
    flags = []
    if p.get("hold"):
        # F-141: the vendor's text can't be written safely (e.g. too many add-ons to fit):
        # neither the text nor the cost change; the reason is shown.
        old_cost = _money(comp["unit_cost"])
        return {"key": comp["key"], "line_index": comp["line_index"],
                "component_index": comp["component_index"], "item_id": comp["item_id"],
                "title": comp["title"], "line_title": comp["line_title"],
                "old_description": comp["description"], "new_description": comp["description"],
                "old_unit_cost": old_cost, "new_unit_cost": old_cost,
                "line_quantity": comp["quantity"], "product_quantity": p["quantity"],
                "description_changes": False, "cost_changes": False, "changes": False,
                "flags": [p["hold"]], "product": _product_view(p)}
    new_desc, dflag = _new_description(comp["description"], p)
    if dflag:
        flags.append(dflag)
    old_cost = _money(comp["unit_cost"])
    if p["unit_price"] is None:
        new_cost = old_cost
        flags.append("no_price")
        if p.get("price_note"):
            flags.append(p["price_note"])     # O2: which add-on / kit had no usable cost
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


def memory_key(brand, model):
    """The line-memory key of a product: normalized "brand|model" (no customer data), or
    None when there is no model (a brand alone says nothing about the line)."""
    m = _norm(model)
    if not m:
        return None
    return f"{_norm(brand)}|{m}"[:200]


def _remembered_for(prods, remembered):
    """{memory_key: item_id} of `remembered` limited to these products' keys."""
    if not isinstance(remembered, dict):
        return {}
    out = {}
    for p in prods:
        k = memory_key(p["brand"], p["model"])
        iid = _int(remembered.get(k)) if k else None
        if iid and iid != FINAL_ADJUSTMENT_ITEM_ID:
            out[k] = iid
    return out


def build_plan(estimate, products, choices=None, remembered=None):
    """The preview: which product fills which line, and how. `choices` = {ref: key | "skip"}
    for products that are ambiguous without choices (anything else -> ValueError); a key
    may be ANY fillable line (plan["lines"]). `remembered` = {memory_key: item_id}."""
    comps = _all_components(estimate)
    by_key = {c["key"]: c for c in comps}
    usable = [c for c in comps if c["item_id"] != FINAL_ADJUSTMENT_ITEM_ID]
    usable_keys = {c["key"] for c in usable}
    prods = [_product(p) for p in products or []]
    memory = _remembered_for(prods, remembered)
    entries = []
    for p in prods:
        mk = memory_key(p["brand"], p["model"])
        found = [c for c in usable if c["item_id"] == memory[mk]] if mk in memory else []
        why, kind = None, "remembered" if found else "type"
        if not found:
            found, why = _candidates(p, comps)
        if not found:
            if usable:
                entries.append({"p": p, "status": "ambiguous", "cands": [],
                                "reason": f"{why} Pick a line for it, or leave it out."})
            else:
                entries.append({"p": p, "status": "not_on_estimate", "reason": why, "cands": []})
            continue
        found, conflict = _narrow(p, found)
        what = "remembered" if kind == "remembered" else p["item_type"]
        if len(found) == 1 and not conflict:
            entries.append({"p": p, "status": "matched", "key": found[0]["key"], "cands": found,
                            "remembered": kind == "remembered"})
        elif conflict:
            entries.append({"p": p, "status": "ambiguous", "cands": found,
                            "reason": ("The line used last time is for another room. "
                                       if kind == "remembered" else
                                       f"The only {what} line is for another room. ")
                                      + "Pick it to use it anyway, or another line, or skip."})
        else:
            entries.append({"p": p, "status": "ambiguous", "cands": found,
                            "reason": ("More than one line like the one used last time."
                                       if kind == "remembered" else
                                       f"More than one {what} line on this estimate.")})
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
    # The user's picks: for "Which line?" products AND (E6b) matched ones (a matched product
    # moved to another line frees its old one; "skip" leaves it out). Validated against
    # every fillable line; two products on one line are refused below.
    choices = choices if isinstance(choices, dict) else {}
    by_ref = {e["p"]["ref"]: e for e in entries}
    for ref, pick in choices.items():
        e = by_ref.get(str(ref))
        if e is None or e["status"] not in ("ambiguous", "matched"):
            raise ValueError("A line choice was made for a product that can't take one. "
                             "Check the estimate again.")
        if pick == "skip":
            e.update(status="skipped", reason="Skipped by you.")
        elif isinstance(pick, str) and pick in usable_keys:
            e.update(status="matched", key=pick, chosen=True, remembered=False)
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
            "matched": [], "ambiguous": [], "not_on_estimate": [], "skipped": [],
            "lines": [_candidate_view(c) for c in usable], "memory": memory}
    for e in entries:
        view = _product_view(e["p"])
        if e["status"] == "matched":
            ch = _change(e["p"], by_key[e["key"]])
            ch["chosen"] = bool(e.get("chosen"))
            if e.get("remembered"):
                ch["flags"].insert(0, "remembered")
            plan["matched"].append(ch)
        elif e["status"] == "ambiguous":
            plan["ambiguous"].append({"product": view, "reason": e["reason"],
                                      "candidates": [_candidate_view(c) for c in e["cands"]]})
        else:
            plan[e["status"]].append({"product": view, "reason": e["reason"]})
    plan["change_count"] = sum(1 for m in plan["matched"] if m["changes"])
    return plan


def picks_to_remember(plan):
    """{memory_key: item_id} for the lines the USER picked in `plan` (matched + chosen, a
    real item id, not the Final Price Adjustment). The caller stores it only after that
    plan's write was verified."""
    out = {}
    for m in (plan or {}).get("matched") or []:
        if not isinstance(m, dict) or not m.get("chosen"):
            continue
        prod = m.get("product") if isinstance(m.get("product"), dict) else {}
        k = memory_key(prod.get("brand"), prod.get("model"))
        iid = _int(m.get("item_id"))
        if k and iid and iid != FINAL_ADJUSTMENT_ITEM_ID:
            out[k] = iid
    return out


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


# F-136: how each field is compared. Only these are numbers (money, quantities, rates, ids,
# the due date as epoch seconds), so FieldPulse's "250.00" == 250. Flags compare as true/false
# (1 == true). EVERYTHING else is text, compared as exact text (outer spaces / Windows line ends
# ignored): "00123" is not "123" in a reference, SKU, title or description.
_NUMBER_KEYS = frozenset({
    "total", "subtotal", "tax_rate", "status_id", "status_workflow_id", "customer_id", "job_id",
    "project_id", "due_date", "commission_recipient_id", "commission_percent", "line_number",
    "line_quantity", "group_number", "id", "item_id", "quantity", "unit_price", "unit_cost",
    "automatic_markup_percentage"})
_FLAG_KEYS = frozenset({"taxable", "is_optional", "is_selected", "is_hidden"})
_FLAG_WORDS = {"1": True, "true": True, "0": False, "false": False}


def _field(value, key):
    """One field's value for comparing, by what the field `key` is (F-136): None == "";
    a number field as a number; a flag as true/false; any other field as text."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    if key in _NUMBER_KEYS:
        return _dec(value)
    if key in _FLAG_KEYS:
        if isinstance(value, bool):
            return value
        return _FLAG_WORDS.get(str(value).strip().casefold(), _text(value))
    if isinstance(value, bool):
        return value
    return _text(value)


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
            if _field(bl.get(k), k) != _field(al.get(k), k):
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
                if _field(b.get(k), k) != _field(a.get(k), k):
                    diffs.append(f"{b.get('title') or 'An item'}: {label} changed from "
                                 f"{b.get(k)} to {a.get(k)}.")
    return diffs


def _canon(value, key=None):
    """A whole value (body, line, list) for comparing: each field by its key (_field)."""
    if isinstance(value, dict):
        return {k: _canon(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_canon(v, key) for v in value]
    return _field(value, key)


def bodies_match(a, b, key=None):
    """Two PUT bodies (or one field `key` of them) equal: number fields as numbers
    ("100.00" == 100), text fields as exact text (F-136)."""
    return _canon(a, key) == _canon(b, key)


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
        if k != "line_items" and not bodies_match(back.get(k), body.get(k), k):
            diffs.append(f"{k} is {back.get(k)!r}, the saved copy has {body.get(k)!r}.")
    if not diffs and not bodies_match(back, body):
        diffs.append("Other line fields differ from the saved copy.")
    return diffs


# --- R6: "did anyone change the content" (not "was it touched") ---------------------------------
# FieldPulse's QuickBooks sync (or a Save in QBO) bumps an estimate's updated_at without changing
# anything we wrote, so Undo / "edited since" for a VERIFIED Apply compare CONTENT instead: the
# estimate right after that Apply (read back and verified in the same job) against the estimate
# now. Recorded from the read-back, not the raw PUT body: it equals the PUT body on everything
# verify_write checked, and a top-level field FieldPulse set by itself on that PUT (side_changes)
# would otherwise look like an edit forever.

_TOP_LABELS = {"customer_id": "the customer", "job_id": "the job", "project_id": "the project",
               "title": "the estimate title", "tax_rate": "the tax rate",
               "status_workflow_id": "the status workflow", "notes": "the notes",
               "internal_notes": "the internal notes", "reference": "the reference",
               "due_date": "the due date", "commission_recipient_id": "the commission",
               "commission_type": "the commission", "commission_percent": "the commission"}


def written_content(after):
    """The content an estimate read back right after a verified write has, in a JSON-safe
    form to store with the write record: its PUT body (every field we write, component id =
    item id, so regenerated row ids don't count) + total, subtotal, status_id and accepted
    date. None when it can't be built (then the caller keeps the updated_at rule)."""
    if not isinstance(after, dict):
        return None
    try:
        body = build_put_body(after)
    except ValueError:
        return None
    return {"body": body, **{k: after.get(k) for k in
                             ("total", "subtotal", "status_id", "estimate_accept_at")}}


def _was_now(a, b, money=False):
    if money and _money(a) is not None and _money(b) is not None:
        return f" (${_money(a)} → ${_money(b)})"
    if a in (None, "") or b in (None, "") or isinstance(a, (dict, list)) or len(str(a)) > 40:
        return ""
    return f" ({a} → {b})"


def content_changes(written, current):
    """What is different now (`current`, a GET; None = gone) from `written` (written_content
    of the read-back after our verified write), in plain words for the user, e.g. "the status
    changed (Sent → Accepted)", "the Faucet - Bathroom line's text changed". The same fields
    as verify_write / restore_diffs (totals, status, accepted date, line + item counts, every
    line and component field incl. description + my price, every other PUT-body field);
    updated_at and top-level fields outside the PUT body are ignored. [] = same content.
    ValueError when `written` isn't a stored record."""
    if not isinstance(written, dict) or not isinstance(written.get("body"), dict):
        raise ValueError("No stored content to compare.")
    if not isinstance(current, dict) or current.get("deleted_at") not in (None, "", False):
        return ["the estimate was deleted"]
    try:
        now = build_put_body(current)
    except ValueError:
        return ["the estimate couldn't be read completely"]
    was, out = written["body"], []

    def add(text):
        if text not in out:
            out.append(text)

    a, b = written.get("status_id"), current.get("status_id")
    if _field(a, "status_id") != _field(b, "status_id"):
        add(f"the status changed ({status_label(a)} → {status_label(b)})")
    for k, label in (("total", "the total"), ("subtotal", "the subtotal")):
        if _field(written.get(k), k) != _field(current.get(k), k):
            add(f"{label} changed{_was_now(written.get(k), current.get(k), money=True)}")
    if (_field(written.get("estimate_accept_at"), "estimate_accept_at")
            != _field(current.get("estimate_accept_at"), "estimate_accept_at")):
        add("the accepted date changed")
    for k in sorted((set(was) | set(now)) - {"line_items", "status_id"}):
        if _field(was.get(k), k) != _field(now.get(k), k):
            add(f"{_TOP_LABELS.get(k, k.replace('_', ' '))} changed")
    w_lines, n_lines = _lines(was), _lines(now)
    if len(w_lines) != len(n_lines):
        add(f"a group of lines was added or removed ({len(w_lines)} → {len(n_lines)} groups)")
        return out
    for li, (wl, nl) in enumerate(zip(w_lines, n_lines)):
        group = f"the {wl.get('line_title') or nl.get('line_title') or f'group {li + 1}'} group"
        for k in sorted(set(wl) | set(nl)):
            if k == "line_components" or _field(wl.get(k), k) == _field(nl.get(k), k):
                continue
            if k == "line_title":
                add(f"{group}'s title changed{_was_now(wl.get(k), nl.get(k))}")
            elif k == "line_quantity":
                add(f"{group}'s quantity changed{_was_now(wl.get(k), nl.get(k))}")
            elif k == "line_description":
                add(f"{group}'s text changed")
            else:
                add(f"{group}'s layout changed")
        wc, nc = _components(wl), _components(nl)
        if len(wc) != len(nc):
            add(f"a line was added to or removed from {group}")
            continue
        for ci, (w, n) in enumerate(zip(wc, nc)):
            # The estimate "line" Mike sees is the component (e.g. "Faucet - Bathroom").
            name = f"the {w.get('title') or n.get('title') or f'item {ci + 1} of {group}'} line"
            for k in sorted(set(w) | set(n)):
                if _field(w.get(k), k) == _field(n.get(k), k):
                    continue
                if k == "description":
                    add(f"{name}'s text changed")
                elif k == "unit_cost":
                    add(f"{name}'s my price changed{_was_now(w.get(k), n.get(k), money=True)}")
                elif k == "unit_price":
                    add(f"{name}'s price changed{_was_now(w.get(k), n.get(k), money=True)}")
                elif k == "quantity":
                    add(f"{name}'s quantity changed{_was_now(w.get(k), n.get(k))}")
                elif k == "title":
                    add(f"{name}'s title changed{_was_now(w.get(k), n.get(k))}")
                else:
                    add(f"{name}'s item details changed")
    return out


def changes_text(changes, n=3):
    """["a", "b", "c", "d"] -> "a; b; c; and 1 more change"."""
    items = [str(c) for c in changes or []]
    shown = "; ".join(items[:n])
    more = len(items) - n
    return shown + (f"; and {more} more change{'s' if more != 1 else ''}" if more > 0 else "")
