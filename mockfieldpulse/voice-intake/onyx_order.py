"""Onyx order preview (stage O1, 2026-11-27): the one place for Onyx logic.

Pure: no I/O, no env, no Claude, no FieldPulse. vendor_documents.read_vendor_document asks
Claude (the same single call) for an extra `onyx` object when the PDF is an Onyx "ORDER
PREVIEW"; this module validates it. O2 (later) will fill the customer's existing estimate
from fill_products(); O1 only reads, stores and shows.

Entry points:

    is_onyx(vendor, raw_onyx) -> bool
        Onyx order preview: raw_onyx is an object AND (the vendor read names Onyx OR Claude
        saw the header markers, raw_onyx.order_preview is true). No `onyx` object = today's
        generic reading, unchanged.

    read(raw_onyx, job_name=None, document_number=None) -> {onyx, lines, checks}
        onyx  = {reference, job_name, po, price_kind: cost|list|none|unclear,
                 kits: [{number, title, kit_id, cost, type_guess, base: {size, color, finish,
                         curb, drain}, walls: {height, color, style}, parts: [{title, item}]}],
                 items: [{number, title, item_no, color, finish, quantity, cost, unit_cost,
                          type_guess}],
                 order_total_cost}
                (money = Decimal strings "1203.57" or null)
        lines = the reader's generic line shape, ONE per kit + one per item (what the
                document page and the combined vendor material list use, so kit parts are
                never lines and never counted twice); [] when no kit or item was read
                (F-139: the caller then keeps the model's own lines ONLY as evidence in
                onyx.lines_as_read, never in `lines`, so nothing unchecked is listed).
        checks = [{level, code, message}] (warnings only; nothing is ever blocked).

    fill_products(onyx) -> [product]      O2: the estimate_fill.build_plan product shape
                                          (like ferguson_cart.fill_products), source "onyx":
                                          one per kit (Shower Base, Mike's labels as `block`)
                                          + ONE for all add-ons (Corner Seat / Accessories)
    kit_labels(kit) -> {"Base Size": .., "Base Height": Low|Mid|High|as printed, "Base Color": ..,
                        "Drain": LH|RH|center|None, "Wall Style": .., "Wall Height": .., "Wall Color": ..}
                        (null = not on the PDF); labels_text(labels) -> his "Label- value" lines

Flag, don't fabricate:
  - A price counts ONLY when its printed label says cost ("Cost:", "Total Cost for ... Kit",
    "Total Cost (Does NOT Include Sales Tax)"). A list price (label with List / MSRP / Retail)
    -> cost null, price_kind "list" + a warning. Any other label (or none) -> cost null,
    "unclear" + a warning.
  - Kit parts never carry a price; anything marked "Part of Kit" is a part, never an add-on.
  - Quantity > 1 with one printed cost: the printed amount is kept as `cost`, `unit_cost` is
    null + a warning (per piece or for all of them is not known).
  - Kit + item costs vs the order's total cost: a warning when they differ.
  - type_guess only where it is clear: kit -> "Shower Base", "corner seat" -> "Corner Seat",
    "niche" / "caddy" -> "Niche"; else null.
"""

from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from estimate_fill import SHOWER_LABELS   # pure; Mike's shower-line labels

BRAND = "Onyx"
PRICE_KINDS = ("cost", "list", "none", "unclear")
MAX_KITS = 50
MAX_ITEMS = 150
MAX_PARTS = 40
_MAX_AMOUNT = Decimal("10000000")
_MAX_QTY = 9999
_CENT = Decimal("0.01")
_TOLERANCE = Decimal("0.05")
_LIMITS = {"title": 255, "short": 80, "summary": 1000}

# The vendor-agnostic types estimate_fill.TYPE_ITEM_IDS maps (test_onyx_order checks they exist).
KIT_TYPE = "Shower Base"
_TYPE_RULES = (
    (re.compile(r"\bcorner\s+seat\b", re.I), "Corner Seat"),
    (re.compile(r"\b(?:niche|caddy)\b", re.I), "Niche"),
)

# Mike's form labels on his "Onyx/Swan Shower w/base" line (estimate_fill owns the template rules).
LABEL_KEYS = SHOWER_LABELS

MSG_LIST = "This PDF shows list prices, not your cost. Save it from Onyx with 'my cost'."
MSG_NONE = "This PDF has no prices. Save it from Onyx with 'my cost' to read your cost."
MSG_UNCLEAR = ("Some prices on this PDF aren't labeled as your cost, so they were left out. "
               "Save it from Onyx with 'my cost'.")
MSG_NOTHING = ("The kits and items on this Onyx order couldn't be read separately, so nothing "
               "from it is used in the material list. Upload the PDF again to retry.")


# --- small helpers ------------------------------------------------------------------------

def _text(value, limit="short"):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    elif isinstance(value, float) and math.isfinite(value):
        value = str(int(value)) if value.is_integer() else str(value)
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())[:_LIMITS[limit]].strip()
    return value or None


_AMOUNT = re.compile(r"\$?\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)")


def amount(value):
    """A clean non-negative amount as Decimal ("$1,203.57", 1203.57), else None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, str):
            m = _AMOUNT.fullmatch(value.strip())
            if not m:
                return None
            d = Decimal(m.group(1).replace(",", ""))
        elif isinstance(value, int):
            d = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                return None
            d = Decimal(repr(value))
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d < 0 or d > _MAX_AMOUNT:
        return None
    return d


def _money_str(d):
    if d is None:
        return None
    return str(d.quantize(_CENT, ROUND_HALF_UP)) if -d.as_tuple().exponent <= 2 else str(d)


def _fmt(d):
    return f"${d:,.2f}"


def _qty(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, int) and 1 <= value <= _MAX_QTY:
        return value
    return None


_TITLE_QTY = re.compile(r"^(?:#\s*\d+\s+)?\((\d{1,4})\)\s")


def _title_qty(title):
    """ "(2) Breeze 96" Long ..." -> 2 (Onyx prints the count in the title)."""
    m = _TITLE_QTY.match(title or "")
    return _qty(int(m.group(1))) if m else None


def _price_kind(label, amt):
    """The kind of one printed price, by its printed label; None when nothing is printed."""
    if amt is None:
        return None
    lab = label.casefold() if isinstance(label, str) else ""
    if re.search(r"\blist\b|\bmsrp\b|\bretail\b|\bsuggested\b", lab):
        return "list"
    if re.search(r"\bcost\b", lab):
        return "cost"
    return "unclear"


def _key(value):
    """Kit id compare form: "#3034579" == "3034579"."""
    return re.sub(r"[^0-9A-Za-z]", "", value or "").upper() or None


def _type_guess(title):
    for rx, t in _TYPE_RULES:
        if rx.search(title or ""):
            return t
    return None


# One measurement: 60 | 60.5 | 61 1/2 | 1/2, optionally followed by " / ” / '' / in / inch(es).
_MEASURE = r"(\d+(?:\.\d+)?(?:\s+\d+/\d+)?|\d+/\d+)\s*(?:\"|”|''|in\.?|inch(?:es)?)?"
_SIZE = re.compile(_MEASURE + r"\s*[xX×]\s*" + _MEASURE)


def _size(text):
    """The size as printed; normalised to 60" x 34" (61 1/2" x 35") only when the WHOLE
    value is exactly two such measurements (F-138: a partial match never replaces it)."""
    t = _text(text)
    if not t:
        return None
    m = _SIZE.fullmatch(t)
    if not m:
        return t
    a, b = (" ".join(g.split()) for g in m.groups())
    return f'{a}" x {b}"'


def _drain(text):
    """Center | Left | Right when exactly one is named (and not 'rear'), else None."""
    t = (text or "").casefold() if isinstance(text, str) else ""
    if re.search(r"\brear\b", t):
        return None
    found = {name for rx, name in ((r"\bcent(?:er|re)\b", "Center"), (r"\bleft\b", "Left"),
                                   (r"\bright\b", "Right")) if re.search(rx, t)}
    return found.pop() if len(found) == 1 else None


def _check(level, code, message):
    return {"level": level, "code": code, "message": message}


def _dict(v):
    return v if isinstance(v, dict) else {}


def _list(v):
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


# --- detection + read -----------------------------------------------------------------------

def is_onyx(vendor, raw_onyx):
    if not isinstance(raw_onyx, dict):
        return False
    v = vendor if isinstance(vendor, str) else ""
    return bool(re.search(r"\bonyx\b", v, re.I)) or raw_onyx.get("order_preview") is True


def _part(raw):
    title = _text(raw.get("title"), "title")
    item = _text(raw.get("item"))
    return {"title": title, "item": item} if (title or item) else None


def read(raw_onyx, job_name=None, document_number=None):
    """See the module docstring. raw_onyx must be a dict (is_onyx true)."""
    raw = _dict(raw_onyx)
    checks, kinds = [], []

    kits = []
    for rk in _list(raw.get("kits"))[:MAX_KITS]:
        parts = [p for p in (_part(x) for x in _list(rk.get("parts"))) if p][:MAX_PARTS]
        title = _text(rk.get("title"), "title")
        kit_id = _text(rk.get("kit_id"))
        if not (title or kit_id or parts):
            continue
        amt = amount(rk.get("price"))
        kind = _price_kind(rk.get("price_label"), amt)
        kinds.append(kind)
        base, walls = _dict(rk.get("base")), _dict(rk.get("walls"))
        kits.append({
            "number": _text(rk.get("number")), "title": title, "kit_id": kit_id,
            "cost": _money_str(amt) if kind == "cost" else None, "type_guess": KIT_TYPE,
            "base": {"size": _size(base.get("size")), "color": _text(base.get("color")),
                     "finish": _text(base.get("finish")), "curb": _text(base.get("curb")),
                     "drain": _drain(base.get("drain"))},
            "walls": {"height": _text(walls.get("height")), "color": _text(walls.get("color")),
                      "style": _text(walls.get("style"))},
            "parts": parts,
        })

    items, orphans, qty_warn = [], {}, []
    for ri in _list(raw.get("items"))[:MAX_ITEMS]:
        title = _text(ri.get("title"), "title")
        item_no = _text(ri.get("item_no"))
        if not (title or item_no):
            continue
        pok = _key(_text(ri.get("part_of_kit")))
        if pok:     # "Part of Kit: #..." = a kit part: never an add-on, never priced
            part = {"title": title, "item": item_no}
            kit = next((k for k in kits if _key(k["kit_id"]) == pok), None)
            if kit is not None:
                if len(kit["parts"]) < MAX_PARTS:
                    kit["parts"].append(part)
            else:
                orphans.setdefault(pok, []).append(part)
            continue
        amt = amount(ri.get("price"))
        kind = _price_kind(ri.get("price_label"), amt)
        kinds.append(kind)
        quantity = _qty(ri.get("quantity")) or _title_qty(title)
        cost = amt if kind == "cost" else None
        unit_cost = cost
        if cost is not None and quantity is not None and quantity > 1:
            unit_cost = None
            qty_warn.append((title or item_no, quantity, cost))
        items.append({
            "number": _text(ri.get("number")), "title": title, "item_no": item_no,
            "color": _text(ri.get("color")), "finish": _text(ri.get("finish")),
            "quantity": quantity, "cost": _money_str(cost), "unit_cost": _money_str(unit_cost),
            "type_guess": _type_guess(title),
        })
    for kit_id, parts in orphans.items():
        kits.append({"number": None, "title": None, "kit_id": kit_id, "cost": None,
                     "type_guess": KIT_TYPE,
                     "base": dict.fromkeys(("size", "color", "finish", "curb", "drain")),
                     "walls": dict.fromkeys(("height", "color", "style")),
                     "parts": parts[:MAX_PARTS]})
    if orphans:
        checks.append(_check("warn", "onyx_kit_not_found",
                             f"{sum(map(len, orphans.values()))} kit part(s) belong to a kit "
                             "whose own line wasn't found; check the kit on the PDF."))

    total_amt = amount(raw.get("order_total"))
    total_kind = _price_kind(raw.get("order_total_label"), total_amt)
    kinds.append(total_kind)
    order_total_cost = total_amt if total_kind == "cost" else None

    seen = {k for k in kinds if k}
    if not seen:
        price_kind = "none"
    elif len(seen) == 1:
        price_kind = seen.pop()
    else:
        price_kind = "unclear"
    kinds_set = {k for k in kinds if k}
    if "list" in kinds_set:
        checks.append(_check("warn", "onyx_list_prices", MSG_LIST))
    if "unclear" in kinds_set:
        checks.append(_check("warn", "onyx_unclear_prices", MSG_UNCLEAR))
    if price_kind == "none":
        checks.append(_check("info", "onyx_no_prices", MSG_NONE))
    for title, q, c in qty_warn:
        checks.append(_check("warn", "onyx_quantity_cost",
                             f"{title[:60]}: quantity {q} with one cost of {_fmt(c)}; check "
                             "whether the cost is per piece."))
    checks += _total_checks(kits, items, order_total_cost)
    if not kits and not items:
        checks.append(_check("warn", "onyx_not_structured", MSG_NOTHING))

    block = {
        "reference": _text(raw.get("reference")) or _text(document_number),
        "job_name": _text(job_name, "title"),
        "po": _text(raw.get("po")),
        "price_kind": price_kind,
        "kits": kits,
        "items": items,
        "order_total_cost": _money_str(order_total_cost),
    }
    return {"onyx": block, "lines": _lines(block), "checks": checks}


def _total_checks(kits, items, total):
    if total is None:
        return []
    entries = kits + items
    missing = sum(1 for e in entries if e["cost"] is None)
    if not entries or missing == len(entries):
        return []
    if missing:
        return [_check("info", "onyx_total_unchecked",
                       f"{missing} kit(s) or item(s) have no cost, so the order's total cost "
                       "can't be checked.")]
    got = sum((Decimal(e["cost"]) for e in entries), Decimal(0))
    if abs(got - total) > _TOLERANCE:
        return [_check("warn", "onyx_total_mismatch",
                       f"The kit and item costs add up to {_fmt(got)} but the order's total "
                       f"cost is {_fmt(total)}.")]
    return [_check("ok", "onyx_total", "The kit and item costs add up to the order's total cost.")]


# --- generic lines (document page + combined vendor material list) ---------------------------

def kit_summary(kit):
    """ "Base: 60" x 34", White, Gloss Smooth, curb Low Profile, Center drain. Walls: 84",
    White, Wavy Tile." (only what was read)."""
    b, w = _dict(kit.get("base")), _dict(kit.get("walls"))
    base = [b.get("size"), b.get("color"), b.get("finish"),
            f"curb {b['curb']}" if b.get("curb") else None,
            f"{b['drain']} drain" if b.get("drain") else None]
    walls = [w.get("height"), w.get("color"), w.get("style")]
    out = []
    if any(base):
        out.append("Base: " + ", ".join(x for x in base if x) + ".")
    if any(walls):
        out.append("Walls: " + ", ".join(x for x in walls if x) + ".")
    return " ".join(out) or None


def _float(s):
    return float(Decimal(s)) if s is not None else None


def _lines(block):
    lines = []
    for k in block["kits"]:
        parts = "; ".join(p["title"] or p["item"] for p in k["parts"])
        details = " ".join(x for x in (kit_summary(k),
                                        f"Kit includes: {parts}." if parts else None) if x)
        cost = _float(k["cost"])
        lines.append({"part_number": k["kit_id"], "name": k["title"] or "Onyx kit",
                      "details": details[:_LIMITS["summary"]] or None, "notes": None,
                      "quantity": 1, "unit": None, "unit_price": cost, "line_total": cost})
    for it in block["items"]:
        details = "; ".join(f"{lab}: {v}" for lab, v in (("Color", it["color"]),
                                                          ("Finish", it["finish"])) if v)
        lines.append({"part_number": it["item_no"], "name": it["title"] or it["item_no"],
                      "details": details or None, "notes": None, "quantity": it["quantity"],
                      "unit": None, "unit_price": _float(it["unit_cost"]),
                      "line_total": _float(it["cost"])})
    return lines


# --- O2: the products that fill the customer's existing estimate (estimate_fill.build_plan) ---

ACCESSORIES_TYPE = "Corner Seat"     # 8880558 "Onyx Corner Seat / Accessories" holds every add-on
ACCESSORIES_HEAD = "Onyx accessories:"
# F-141: the longest accessories text we write (FieldPulse's own description limit is not
# documented; this keeps one estimate line readable). Over it: every row shortened to qty +
# title; still over it: the line is held (text + cost untouched, flag), never cut.
ACCESSORIES_MAX_CHARS = 4000
_SHORT_TITLE = 60


def _height(curb):
    """Mike's "Base Height" options: Low | Mid | High when exactly one is named ("Mid Height",
    "Low Profile"), else the curb text as printed."""
    t = _text(curb)
    if not t:
        return None
    found = {name for rx, name in ((r"\blow\b", "Low"), (r"\bmid(?:dle)?\b", "Mid"),
                                   (r"\bhigh\b", "High")) if re.search(rx, t, re.I)}
    return found.pop() if len(found) == 1 else t


# Mike's template tokens for the drain ("Drain- LH, RH, center"), used only in the fill text; the
# stored base.drain and the document page keep Center | Left | Right (Nischal, 2026-12-01).
DRAIN_TOKENS = {"Left": "LH", "Right": "RH", "Center": "center"}


def kit_labels(kit):
    """Mike's shower-line form values for one stored kit (LABEL_KEYS order); each None when
    not on the PDF. Drain is his token (LH / RH / center); rear / unclear / several -> None."""
    b, w = _dict(_dict(kit).get("base")), _dict(_dict(kit).get("walls"))
    return {"Base Size": _size(b.get("size")), "Base Height": _height(b.get("curb")),
            "Base Color": _text(b.get("color")), "Drain": DRAIN_TOKENS.get(_drain(b.get("drain"))),
            "Wall Style": _text(w.get("style")), "Wall Height": _text(w.get("height")),
            "Wall Color": _text(w.get("color"))}


def labels_text(labels):
    """'Base Size- 36" x 36"\nBase Height- Mid\n...' (one line per label, LABEL_KEYS order;
    a missing value keeps the label with nothing after it)."""
    lab = _dict(labels)
    return "\n".join(f"{k}- {lab[k]}" if lab.get(k) else f"{k}-" for k in LABEL_KEYS)


def _stored_amount(v):
    return amount(v) if isinstance(v, str) else None


def _addon_line(it, short=False):
    name = _text(it.get("title"), "title") or _text(it.get("item_no")) or "Item"
    q = _qty(it.get("quantity")) or 1
    if short:
        return f"- {q} x {name[:_SHORT_TITLE].rstrip()}" + ("…" if len(name) > _SHORT_TITLE else "")
    look = " ".join(x for x in (_text(it.get("color")), _text(it.get("finish"))) if x)
    return f"- {q} x {name}" + (f" ({look})" if look else "")


def _accessories_text(items):
    """-> (text listing EVERY add-on, None) or (None, hold reason) when even short rows
    don't fit ACCESSORIES_MAX_CHARS."""
    for short in (False, True):
        text = "\n".join([ACCESSORIES_HEAD] + [_addon_line(it, short) for it in items])
        if len(text) <= ACCESSORIES_MAX_CHARS:
            return text, None
    return None, (f"Too many add-ons to fit on one estimate line ({len(items)}). Fill this line "
                  "by hand in FieldPulse: its text and your cost were not changed.")


def fill_products(onyx):
    """A stored onyx block (ONE document) -> estimate_fill products; see _products."""
    o = _dict(onyx)
    return _products(_list(o.get("kits")), _list(o.get("items")))


def customer_products(documents, removed=()):
    """O3: the products of ALL of a customer's done Onyx documents (oldest first), minus the
    items whose key is in `removed`: one Shower Base product per kit across the documents and
    ONE accessories product for every add-on (same rules as fill_products). Item key =
    vendor_materials.item_key(doc id, line index): kit i = line i, add-on j = line kits + j
    (the lines onyx_order.read builds). Every product carries `item_keys`."""
    removed = {k for k in (removed or ()) if isinstance(k, str)}
    kits, items = [], []
    docs = sorted((d for d in documents or [] if isinstance(d, dict) and d.get("status") == "done"),
                  key=lambda d: (str(d.get("created_at") or ""), str(d.get("id") or "")))
    for d in docs:
        r = _dict(d.get("result"))
        o = r.get("onyx")
        if not isinstance(o, dict) or not r.get("lines"):
            continue
        dk, di = _list(o.get("kits")), _list(o.get("items"))
        for i, k in enumerate(dk):
            key = f"{d.get('id')}:{i}"
            if key not in removed:
                kits.append({**k, "_key": key})
        for j, it in enumerate(di):
            key = f"{d.get('id')}:{len(dk) + j}"
            if key not in removed:
                items.append({**it, "_key": key})
    return _products(kits, items)


def _products(kits, items):
    """-> estimate_fill products, source "onyx":
    - ONE per kit: item_type "Shower Base", quantity 1, unit_price = the kit cost (None when
      the PDF has no cost for it), `block` = Mike's label lines with the PDF's values.
    - ONE for ALL add-ons together (corner seat, caddy, shelf, trim, slab, ...): item_type
      "Corner Seat" (his "Onyx Corner Seat / Accessories" line), `block` = one line per add-on,
      unit_price = the SUM of unit cost x quantity; when ANY add-on has no usable cost
      (none printed, a list price, or a cost that may be for several pieces) unit_price is None
      and `price_note` names them (the line's cost is left alone).
    Never a separate product per add-on (and the Niche guess is not used for placement)."""
    out = []
    for i, k in enumerate(kits):
        labels = kit_labels(k)
        cost = _stored_amount(k.get("cost"))
        title = _text(k.get("title"), "title")
        out.append({"ref": f"kit{i}", "item_type": KIT_TYPE, "room": None, "brand": BRAND,
                    "model": _text(k.get("kit_id")), "finish": labels["Base Color"],
                    "quantity": 1, "unit_price": cost, "source": "onyx",
                    "title": title or "Onyx shower kit", "labels": labels,
                    "block": labels_text(labels),
                    "price_note": None if cost is not None else
                    "This PDF has no cost for this kit, so your cost was not changed.",
                    "item_keys": [k["_key"]] if k.get("_key") else []})
    if items:
        total, missing = Decimal(0), []
        for it in items:
            unit = _stored_amount(it.get("unit_cost"))
            if unit is None:
                missing.append(_text(it.get("title"), "title") or _text(it.get("item_no"))
                               or "an add-on")
            else:
                total += unit * (_qty(it.get("quantity")) or 1)
        note = None
        if missing:
            names = "; ".join(m[:60] for m in missing[:5]) + (
                f" and {len(missing) - 5} more" if len(missing) > 5 else "")
            note = (f"No usable cost on this PDF for: {names}. Your cost was not changed "
                    "(check whether a cost is per piece, or save the PDF with 'my cost').")
        text, hold = _accessories_text(items)
        out.append({"ref": "accessories", "item_type": ACCESSORIES_TYPE, "room": None,
                    "brand": BRAND, "model": None, "finish": None, "quantity": 1,
                    # The text and the cost always describe the SAME add-ons (F-141).
                    "unit_price": None if (missing or hold) else total.quantize(_CENT, ROUND_HALF_UP),
                    "source": "onyx", "title": f"Onyx accessories ({len(items)})",
                    "block": text, "price_note": None if hold else note, "hold": hold,
                    "item_keys": [it["_key"] for it in items if it.get("_key")]})
    return out
