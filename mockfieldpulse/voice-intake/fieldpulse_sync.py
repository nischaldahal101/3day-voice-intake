"""Write a finished consultation to REAL FieldPulse, in staged modes.

Entry points (both never raise):

    sync_consultation(job, extraction, manual=False) -> summary dict
    sync_vendor_materials(customer_id, customer=None, documents=None, manual=False)
        -> summary dict   (stage P2: one combined vendor material list per customer;
                           see "Vendor materials list" near the end of this file)
    fill_cart_estimate(user_id, cart_id, action, choices=None)
        -> summary dict   (stage E6: a linked Ferguson cart FILLS the customer's existing
                           estimate: plan (read-only) / apply / undo; see "Ferguson cart" at
                           the end of this file. Replaced E4's new draft estimate + list.)

The worker calls it after the transcript + extraction are already saved on the
job row (docs/FIELDPULSE_API.md §11 "save first"). Everything else is hidden
here: building the requests, the comment text, the return-appointment date
parsing, the mode gate, the HTTP call, and the durable per-step record
(Postgres `fieldpulse_writes`, via jobs.py).

Plan (Nick's decisions, stage 2):
  - `comment`      always: POST /comments on the customer (summary, close score,
                   likelihood, budget, scope, timeline, return appointment,
                   what was not mentioned).
  - `return_task`  only when the extraction has a usable return appointment
                   date AND time (validated, see below): POST /jobs type "task",
                   UNASSIGNED (no `assignments`). Missing/vague date -> the step
                   is `skipped` and the comment says why (flag, don't fabricate).
  - `material_list` (stage 1a, DRY-RUN build) only when the extraction lists
                   materials: POST /material-list, a separate DRAFT list
                   ("Consultation materials (draft): <name>") grouped by area,
                   every line at price 0 / cost 0 and quantity as said (else 1,
                   with "Quantity not mentioned"). Stage 1b: a material with a stored
                   `catalog_item` (worker match) uses that item (name, type, default
                   prices unless FIELDPULSE_MATERIAL_CATALOG_PRICES=off); the rest use
                   the placeholder FIELDPULSE_MATERIAL_ITEM_ID (dropped if unset). No materials, or an older
                   extraction without a `materials` key -> `skipped`.
  No pipeline moves, no custom fields, no consultation job.

Mode (env FIELDPULSE_WRITE_MODE, read on every call; Ferguson carts only
(fill_cart_estimate): FIELDPULSE_CART_WRITE_MODE overrides it when set, same values and
fallback, 2026-11-17; consultations and vendor lists never read it):
  dry_run             DEFAULT, and the fallback for any unknown value. Builds and
                      records the exact requests (status `planned`). Sends nothing.
  off                 Does nothing at all (no rows, no requests).
  test_customer_only  Sends ONLY when the job's customer id equals
                      FIELDPULSE_TEST_CUSTOMER_ID. Any other customer -> `skipped`.
  live                Sends for every customer.
Sending also needs FIELDPULSE_WRITE_BASE_URL + FIELDPULSE_WRITE_API_KEY. These
are NEW names on purpose: the old mock FIELDPULSE_BASE_URL can never become a
real write target, and this module never reads FIELDPULSE_READ_* (the picker's
read-only key).

Idempotency: one row per (job_id, step). A `succeeded` step is never sent
again. A `sent` step (request went out, no answer: timeout or dropped
connection) is never re-sent automatically either, because FieldPulse may have
created it and its list filters are ignored (we can't check by reading back).
Only `planned` and `failed` steps are (re)tried, up to _MAX_ATTEMPTS.
A step first recorded in dry_run (row mode = "dry_run") is NEVER sent or
rewritten automatically after the mode changes (reported as "held"); only an
explicit manual send may release it. jobs.py enforces the same rule in SQL.

Manual send (stage 3 admin "Send to FieldPulse"; the worker calls
sync_consultation(..., manual=True)): the SAME mode gate decides. Not allowed
(dry_run / off / test_customer_only for another customer / no write config)
-> nothing is sent and the message says "Not sent: <why>". Allowed -> held
dry-run rows are released (jobs.release_held_fieldpulse_writes) and the plan
is recorded + sent like a normal run, with a higher attempt cap for failed
steps. `succeeded` and `sent` steps are never re-sent, manual or not.

Return appointment: the worker tells the extractor the consultation date
(consultation_reference), so the AI can fill resolved_date / resolved_time.
parse_return_appointment re-checks them deterministically against that date
and the spoken phrase (after the consultation, within 180 days, weekday and
relative words consistent, time actually said); any doubt -> no task, and the
comment says why. Without resolved fields it falls back to explicit dates in
the phrase.

UNVERIFIED against real FieldPulse (stage 4 confirms on the test customer):
  - POST /comments body: {"commentable_type", "commentable_id", "text"}.
    commentable_type value for customers (env FIELDPULSE_COMMENT_COMMENTABLE_TYPE,
    default "customer"; may need a class name like "App\\Customer").
  - POST /jobs type "task" without `assignments` (doc §5 always sent one).
  - `tags` write shape ([<tag id>]); only sent when FIELDPULSE_AI_JOB_TAG_ID is set.
  - POST /material-list body (from the public API reference, never tried on
    our account): {customer_id, is_template: false, title, notes, groupings:
    [{order_number, title, type "group", component_visibility, price_visibility,
    line_items: [{item_id null, title, description, quantity, unit_price,
    unit_cost, type "product", unit_measure}]}]}. status_id is omitted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import vendor_materials
from observability import report

logger = logging.getLogger("voice_intake.fieldpulse_sync")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

MODES = ("off", "dry_run", "test_customer_only", "live")
SEND_MODES = ("test_customer_only", "live")
DEFAULT_MODE = "dry_run"
DEFAULT_TIMEZONE = "America/Chicago"
DEFAULT_COMMENTABLE_TYPE = "customer"   # UNVERIFIED, see module docstring

# FieldPulse rejects longer comments: HTTP 400 "The text may not be greater than 4000
# characters." (confirmed on the real API 2026-11-05; Laravel max:4000 counts characters).
# 3900 leaves a margin; the body is trimmed at a line break and the footer is kept.
MAX_COMMENT_CHARS = 3900
_MAX_LINK_CHARS = 500         # admin link line in the comment footer (longer -> plain fallback)
_FIELD_CHARS = 600            # one extracted text field inside the comment
_MAX_ATTEMPTS = 3
_MANUAL_MAX_ATTEMPTS = 10     # manual "Retry" may go past the automatic cap
_RESPONSE_CHARS = 4000        # stored response body cap
_CONNECT_TIMEOUT = 5
_READ_TIMEOUT = 15
_TASK_MINUTES = 60
_TASK_JOB_TYPE = "Return Presentation Appointment"   # free text (doc §4)
_MATERIAL_STEP = "material_list"
_MATERIAL_TITLE_CHARS = 255       # FieldPulse max for list/grouping/line titles
_MATERIAL_NOTES_CHARS = 10000     # FieldPulse max for list notes
_MATERIAL_DESC_CHARS = 1000       # our cap for one line description (API max unknown)
_MATERIAL_UNIT_CHARS = 255
_MAX_MATERIAL_LINES = 60          # a draft list; the rest are named in the notes count
_MAX_MATERIAL_GROUPS = 20
_OTHER_AREA = "Other"
_NO_MATERIALS = "No materials mentioned"
_MATERIALS_NOT_CAPTURED = ("Materials were not captured for this consultation "
                           "(processed before material lists were added)")
_MATERIALS_UNREADABLE = "The materials list from this consultation could not be read"
# A config gap, not a decision: once the env var is set, the admin's Send/Retry sends it
# (admin_panel counts a send-mode row skipped for this reason as needing attention).
MATERIAL_ITEM_MISSING = "FIELDPULSE_MATERIAL_ITEM_ID is not set"
_HELD_REASON = ("planned during a dry run, so it is never sent automatically; "
                "send it by hand from the admin page")
# Part-of-day windows from doc §5 (local time, hours).
_DAY_PARTS = {"morning": (9, 12), "afternoon": (12, 15), "evening": (15, 17)}


# --- Config -------------------------------------------------------------------

def _read_mode(var):
    """The mode set in env `var` (lower-cased), None when absent/empty, DEFAULT_MODE
    (+ a warning) for an unknown value."""
    raw_mode = (os.environ.get(var) or "").strip().lower()
    if not raw_mode:
        return None
    if raw_mode not in MODES:
        logger.warning("Unknown %s %r -> %s", var, raw_mode, DEFAULT_MODE)
        return DEFAULT_MODE
    return raw_mode


def _config(cart=False):
    """Read env on every call (so a Render env change + restart is all it takes,
    and tests can patch os.environ). Never reads FIELDPULSE_READ_* or the mock's
    FIELDPULSE_BASE_URL / FIELDPULSE_API_KEY.
    cart=True (fill_cart_estimate only): FIELDPULSE_CART_WRITE_MODE, when set, replaces
    FIELDPULSE_WRITE_MODE; absent/empty -> the main mode exactly. Everything else
    (base URL, key, test customer, item id) is shared."""
    mode = _read_mode("FIELDPULSE_WRITE_MODE") or DEFAULT_MODE
    if cart:
        mode = _read_mode("FIELDPULSE_CART_WRITE_MODE") or mode
    tz_name = (os.environ.get("FIELDPULSE_TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 — bad tz name must not break the sync
        logger.warning("Unknown FIELDPULSE_TIMEZONE %r -> %s", tz_name, DEFAULT_TIMEZONE)
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    return {
        "mode": mode,
        "base_url": (os.environ.get("FIELDPULSE_WRITE_BASE_URL") or "").strip().rstrip("/"),
        "api_key": (os.environ.get("FIELDPULSE_WRITE_API_KEY") or "").strip(),
        "test_customer_id": _int_id(os.environ.get("FIELDPULSE_TEST_CUSTOMER_ID")),
        "commentable_type": (os.environ.get("FIELDPULSE_COMMENT_COMMENTABLE_TYPE") or "").strip()
                            or DEFAULT_COMMENTABLE_TYPE,
        "tag_id": _int_id(os.environ.get("FIELDPULSE_AI_JOB_TAG_ID")),
        # FieldPulse refuses a material-list line without an item_id (NOT NULL in its DB),
        # so every draft line links to one $0 placeholder item in Mike's item list.
        "material_item_id": _int_id(os.environ.get("FIELDPULSE_MATERIAL_ITEM_ID")),
        # Lines matched to Mike's item list carry its default price/cost unless "off".
        "material_catalog_prices": (os.environ.get("FIELDPULSE_MATERIAL_CATALOG_PRICES")
                                    or "").strip().lower() != "off",
        "admin_base_url": (os.environ.get("ADMIN_BASE_URL") or "").strip().rstrip("/"),
        "tz": tz,
    }


def _int_id(value):
    """A positive integer id from an int or a digit string, else None.
    Mock ids ("cust_...") and anything else -> None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    s = str(value).strip()
    if re.fullmatch(r"[0-9]{1,18}", s) and int(s) > 0:
        return int(s)
    return None


def _send_gate(cfg, customer_id):
    """(allowed, reason). The ONLY place that decides whether anything is sent."""
    if cfg["mode"] not in SEND_MODES:
        return False, f"mode is {cfg['mode']}"
    if not cfg["base_url"] or not cfg["api_key"]:
        return False, "FIELDPULSE_WRITE_BASE_URL / FIELDPULSE_WRITE_API_KEY are not set"
    if cfg["mode"] == "test_customer_only":
        if cfg["test_customer_id"] is None:
            return False, "FIELDPULSE_TEST_CUSTOMER_ID is not set"
        if customer_id != cfg["test_customer_id"]:
            return False, "test_customer_only mode and this is not the test customer"
    return True, None


# --- Small text helpers ---------------------------------------------------------

def _txt(value, limit=_FIELD_CHARS):
    """Trimmed one-paragraph string, or None. Non-strings (except numbers) -> None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = re.sub(r"[ \t]+", " ", value).strip()
    if not value:
        return None
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value


def _num(value, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value < lo or value > hi:   # NaN / out of range
        return None
    return int(value) if float(value).is_integer() else value


def _money(value):
    n = _num(value, 0, 10_000_000)
    return f"${n:,.0f}" if n is not None else None


def _yes_no(value):
    v = value.strip().lower() if isinstance(value, str) else None
    return v if v in ("yes", "no") else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _fmt_day(d):
    return f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}"


def _fmt_time(dt):
    hour = dt.hour % 12 or 12
    return f"{hour}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def _fmt_window(start, end):
    return f"{_fmt_day(start.date())}, {_fmt_time(start)}–{_fmt_time(end)}"


def _consultation_day(job, tz):
    """The consultation's local date: the job's created_at in the branch tz."""
    raw = job.get("created_at")
    dt = None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date()


def consultation_reference(job):
    """(date, timezone name) of the consultation: job created_at in
    FIELDPULSE_TIMEZONE. The worker hands this to the extractor so relative
    return dates can be resolved; build_plan validates against the same day.
    Never raises."""
    try:
        tz = _config()["tz"]
        return _consultation_day(job, tz), getattr(tz, "key", None) or DEFAULT_TIMEZONE
    except Exception as exc:  # noqa: BLE001 — a reference date is optional
        logger.exception("consultation_reference failed")
        report(exc, "consultation_reference failed", job_id=_dict(job).get("id"))
        return None, None


def customer_name(job):
    """Display name from the job's customer snapshot (display only, never sent)."""
    c = _dict(job.get("customer"))
    name = _txt(c.get("display_name"), 120)
    if not name:
        name = _txt(" ".join(p for p in (_txt(c.get("first_name"), 60),
                                         _txt(c.get("last_name"), 60)) if p), 120)
    if name:
        return name
    cid = _int_id(job.get("customer_id"))
    return f"customer #{cid}" if cid else "the customer"


# --- Return appointment parsing ------------------------------------------------

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MONTH_RE = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
             r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_ISO_DATE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_MONTH_DAY = re.compile(r"\b" + _MONTH_RE + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4})\b)?")
_DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH_RE
                        + r"\b\.?(?:,?\s+(\d{4})\b)?")
_NUM_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\b")
_MERIDIEM = r"(a\.?\s?m\.?|p\.?\s?m\.?)(?![a-z])"
_TIME_RANGE = re.compile(r"\b(\d{1,2})(?::([0-5]\d))?\s*(?:" + _MERIDIEM + r")?\s*(?:-|–|to)\s*"
                         r"(\d{1,2})(?::([0-5]\d))?\s*" + _MERIDIEM)
_TIME_12H = re.compile(r"\b(\d{1,2})(?::([0-5]\d))?\s*" + _MERIDIEM)
_TIME_24H = re.compile(r"\b(1[3-9]|2[0-3]):([0-5]\d)\b")
_NOON = re.compile(r"\bnoon\b")
# "6 or 7 pm", "6/7pm": a choice, not a time.
_TIME_CHOICE = re.compile(r"\b\d{1,2}(?::[0-5]\d)?\s*(?:" + _MERIDIEM + r")?\s*(?:or|/)\s*"
                          r"\d{1,2}(?::[0-5]\d)?\s*" + _MERIDIEM)
_IMPLICIT_YEAR_DAYS = 180    # "November 12" (no year) must be within ~6 months
_RESOLVED_MAX_DAYS = 180     # an AI-resolved return date must be within ~6 months
_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_HHMM = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
              "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_WORD_HOUR = r"(" + "|".join(_NUM_WORDS) + r")"
# Spoken minutes right after a word hour ("five-thirty", "seven forty-five"); hyphen or one
# space. Only the quarter-hours: "five ten" / "five fifty" are too often a height or a price.
_MINUTE_WORDS = {"fifteen": 15, "thirty": 30, "forty five": 45}
_WORD_MIN = r"(fifteen|thirty|forty[ -]five)"
_UNIT_AFTER = r"\s*(?:days?|weeks?|months?|years?)\b"
# A word hour's minutes: ":30" digits or a spoken quarter-hour.
# The lookahead: a longer spoken minute ("thirty-five") isn't read as "thirty"; the match
# falls back to the bare hour, exactly as before word minutes were read (F-61).
_WORD_HOUR_MIN = r"(?::([0-5]\d)|[ -]" + _WORD_MIN + r"\b(?![\s\-‐-―−]+(?:one|two|three|four|five|six|seven|eight|nine)\b))?"
# A bare hour with no am/pm: "at 6", "around 7:30", "around five-thirty", "six o'clock".
# Groups: (1,2) "at 6[:30]"; (3,4,5) "at six[:30| thirty]"; (6,7) "6[:30] o'clock";
# (8,9,10) "six[:30| thirty] o'clock". The lookahead right after a word hour rejects
# "at five thirty days" so backtracking can't fall back to a bare "at five".
_BARE_HOUR = re.compile(r"\b(?:at|around|about|by)\s+(?:(\d{1,2})(?::([0-5]\d))?\b"
                        r"|" + _WORD_HOUR + r"\b(?![ -](?:" + _WORD_MIN[1:] + _UNIT_AFTER + r")"
                        + _WORD_HOUR_MIN + r")"
                        r"(?!" + _UNIT_AFTER + r")"
                        r"|\b(?:(\d{1,2})(?::([0-5]\d))?|" + _WORD_HOUR + _WORD_HOUR_MIN
                        + r")\s*o'?\s?clock\b")
_PM_WORDS = re.compile(r"\b(?:afternoon|evening|tonight|night)\b")
_AM_WORDS = re.compile(r"\bmorning\b")


def _to_24h(hour, minute, meridiem):
    hour = int(hour)
    minute = int(minute or 0)
    if not 1 <= hour <= 12:
        return None
    pm = meridiem.replace(".", "").replace(" ", "").startswith("p")
    if hour == 12:
        hour = 12 if pm else 0
    elif pm:
        hour += 12
    return hour, minute


def _find_dates(text, ref):
    """All explicit calendar dates in text -> (set of dates, error or None, spans).
    A missing year resolves to the first such date on/after the consultation."""
    found = set()
    spans = []
    implicit = []

    def add(y, m, d, span):
        spans.append(span)
        try:
            if y is None:
                cand = date(ref.year, m, d)
                if cand < ref:
                    cand = date(ref.year + 1, m, d)
                implicit.append(cand)
            else:
                y = int(y)
                if y < 100:
                    y += 2000
                cand = date(y, m, d)
        except ValueError:
            return "a date in it is not a real calendar date"
        found.add(cand)
        return None

    errors = []
    for m in _ISO_DATE.finditer(text):
        errors.append(add(m.group(1), int(m.group(2)), int(m.group(3)), m.span()))
    for m in _MONTH_DAY.finditer(text):
        errors.append(add(m.group(3), _MONTHS[m.group(1)[:3]], int(m.group(2)), m.span()))
    for m in _DAY_MONTH.finditer(text):
        if any(s[0] <= m.start() < s[1] for s in spans):
            continue
        errors.append(add(m.group(3), _MONTHS[m.group(2)[:3]], int(m.group(1)), m.span()))
    for m in _NUM_DATE.finditer(text):
        errors.append(add(m.group(3), int(m.group(1)), int(m.group(2)), m.span()))
    err = next((e for e in errors if e), None)
    if not err and any(d > ref + timedelta(days=_IMPLICIT_YEAR_DAYS) for d in implicit):
        err = "the date has no year and is months away (unclear)"
    return found, err, spans


def parse_return_appointment(return_appointment, reference_day, tz):
    """-> (window, reason). window = (start, end) aware datetimes in tz, or None
    with a plain-language reason.

    Two sources, both deterministic checks (on any doubt: no window):
      - the AI's resolved_date / resolved_time (it was told the consultation
        date), validated against the spoken phrase in `details`;
      - otherwise the spoken phrase itself, explicit dates and times only
        ("next Thursday at six" alone is vague: no task)."""
    ra = _dict(return_appointment)
    scheduled = ra.get("scheduled")
    if scheduled not in (True, "true", "True"):
        if scheduled in (False, "false", "False"):
            return None, "no return appointment was scheduled"
        return None, "return appointment was not mentioned"
    details = _txt(ra.get("details"), 300)
    if ra.get("resolved_date") not in (None, ""):
        return _check_resolved(ra.get("resolved_date"), ra.get("resolved_time"),
                               details, reference_day, tz)
    if not details:
        return None, "it was scheduled but no date or time was captured"
    return _parse_explicit(details.lower(), reference_day, tz)


def _mask(text, spans):
    """Blank out the date spans so "11/12" or "2026" can't be read as a time."""
    masked = list(text)
    for a, b in spans:
        masked[a:b] = " " * (b - a)
    return "".join(masked)


def _parse_explicit(text, reference_day, tz):
    """The spoken phrase alone: exactly one explicit calendar date + time."""
    dates, err, spans = _find_dates(text, reference_day)
    if err:
        return None, err
    if not dates:
        return None, "no exact calendar date was given"
    if len(dates) > 1:
        return None, "more than one date was mentioned"
    day = next(iter(dates))
    if day < reference_day:
        return None, "the date is before the consultation"
    if day > reference_day + timedelta(days=400):
        return None, "the date is more than a year out"
    named = [w for w in _WEEKDAYS if re.search(rf"\b{w}\b", text)]
    if named and (len(named) > 1 or named[0] != _WEEKDAYS[day.weekday()]):
        return None, "the weekday doesn't match the date"
    window, reason, _kind, _bare = _parse_time(_mask(text, spans), day, tz)
    return window, reason


def _hour_value(token):
    return _NUM_WORDS[token] if token in _NUM_WORDS else int(token)


def _parse_time(masked, day, tz):
    """Time of day from the (date-masked) phrase.
    -> (window, reason, kind, bare). kind: "exact" (am/pm, 24h, noon, range,
    or a bare hour + morning/evening), "daypart" (morning/afternoon/evening
    only), "bare" (an hour with no am/pm: window None, bare = (h, m)),
    "none" (no time at all) or "bad" (unclear / several times)."""
    def at(hm, minutes=_TASK_MINUTES):
        start = datetime(day.year, day.month, day.day, *hm, tzinfo=tz)
        return start, start + timedelta(minutes=minutes)

    if _TIME_CHOICE.search(masked):
        return None, "more than one time was mentioned", "bad", None
    m = _TIME_RANGE.search(masked)
    if m:
        end_hm = _to_24h(m.group(4), m.group(5), m.group(6))
        start_hm = _to_24h(m.group(1), m.group(2), m.group(3) or m.group(6))
        if not start_hm or not end_hm:
            return None, "the time is not a real clock time", "bad", None
        start = datetime(day.year, day.month, day.day, *start_hm, tzinfo=tz)
        end = datetime(day.year, day.month, day.day, *end_hm, tzinfo=tz)
        if end <= start:
            return None, "the time range is unclear", "bad", None
        return (start, end), None, "exact", None
    times = set()
    for t in _TIME_12H.finditer(masked):
        hm = _to_24h(t.group(1), t.group(2), t.group(3))
        if not hm:
            return None, "the time is not a real clock time", "bad", None
        times.add(hm)
    for t in _TIME_24H.finditer(masked):
        times.add((int(t.group(1)), int(t.group(2))))
    if _NOON.search(masked):
        times.add((12, 0))
    if len(times) > 1:
        return None, "more than one time was mentioned", "bad", None
    if times:
        return at(next(iter(times))), None, "exact", None

    bares = set()
    for b in _BARE_HOUR.finditer(masked):
        g = b.groups()
        tok, minute = next((g[i], g[i + 1] or (g[i + 2] if i in (2, 7) else None))
                           for i in (0, 2, 5, 7) if g[i])
        hour = _hour_value(tok)
        if not 1 <= hour <= 12:
            return None, "the time is not a real clock time", "bad", None
        if minute and not minute.isdigit():
            minute = _MINUTE_WORDS[re.sub(r"[ -]", " ", minute)]
        bares.add((hour, int(minute or 0)))
    if len(bares) > 1:
        return None, "more than one time was mentioned", "bad", None
    pm, am = bool(_PM_WORDS.search(masked)), bool(_AM_WORDS.search(masked))
    if bares:
        bare = next(iter(bares))
        if pm != am:                       # "6 in the evening", "at 9 in the morning"
            return at(_to_24h(bare[0], bare[1], "pm" if pm else "am")), None, "exact", None
        return None, "no exact time was given (needs am/pm)", "bare", bare

    parts = [p for p in _DAY_PARTS if re.search(rf"\b{p}\b", masked)]
    if len(parts) == 1:
        h0, h1 = _DAY_PARTS[parts[0]]
        return ((datetime(day.year, day.month, day.day, h0, tzinfo=tz),
                 datetime(day.year, day.month, day.day, h1, tzinfo=tz)), None, "daypart", None)
    if parts:
        return None, "no exact time was given (needs am/pm)", "bad", None
    return None, "no exact time was given (needs am/pm)", "none", None


def _week_index(day, ref, first_weekday):
    """Calendar weeks between ref's week and day's week (weeks start on
    first_weekday: 0 = Monday, 6 = Sunday)."""
    def start(d):
        return d - timedelta(days=(d.weekday() - first_weekday) % 7)
    return (start(day) - start(ref)).days // 7


def _relative_mismatch(text, day, ref):
    """Cheap consistency checks between relative words in the phrase and the
    resolved day. -> reason or None."""
    delta = (day - ref).days
    if re.search(r"\bday after tomorrow\b", text):
        return None if delta == 2 else "it says 'the day after tomorrow'"
    if re.search(r"\btomorrow\b", text):
        return None if delta == 1 else "it says 'tomorrow'"
    if re.search(r"\b(?:today|tonight)\b", text):
        return "it says 'today' or 'tonight'"
    if re.search(r"\bnext week\b", text):
        if 1 not in (_week_index(day, ref, 0), _week_index(day, ref, 6)):
            return "it says 'next week'"
    if re.search(r"\bthis week\b", text):
        if 0 not in (_week_index(day, ref, 0), _week_index(day, ref, 6)):
            return "it says 'this week'"
    if re.search(r"\bnext month\b", text):
        nxt = (ref.year + (ref.month == 12), ref.month % 12 + 1)
        if (day.year, day.month) != nxt:
            return "it says 'next month'"
    wd = r"(?:" + "|".join(_WEEKDAYS) + r")"
    if re.search(r"\bnext\s+" + wd + r"\b", text) and not 1 <= delta <= 14:
        return "it says 'next <weekday>' but the date is not in the next two weeks"
    if re.search(r"\b(?:this|this coming|coming)\s+" + wd + r"\b", text) and not 1 <= delta <= 7:
        return "it says 'this <weekday>' but the date is not in the coming week"
    return None


def _check_resolved(raw_date, raw_time, details, ref, tz):
    """Validate the AI's resolved_date / resolved_time against the consultation
    date and the spoken phrase. -> (window, reason)."""
    m = _ISO_DAY.fullmatch(raw_date.strip()) if isinstance(raw_date, str) else None
    try:
        day = date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    except ValueError:
        day = None
    if day is None:
        return None, "the AI's resolved date is not a valid date"
    seen = f"the AI read it as {_fmt_day(day)}"
    if day <= ref:
        return None, f"{seen}, which is not after the consultation"
    if day > ref + timedelta(days=_RESOLVED_MAX_DAYS):
        return None, f"{seen}, which is more than {_RESOLVED_MAX_DAYS} days out"
    if not details:
        return None, f"{seen}, but what was said wasn't captured, so it can't be checked"
    text = details.lower()

    named = [w for w in _WEEKDAYS if re.search(rf"\b{w}\b", text)]
    if len(named) > 1:
        return None, f"{seen}, but more than one weekday was said"
    if named and named[0] != _WEEKDAYS[day.weekday()]:
        return None, f"{seen}, but the weekday said ({named[0].capitalize()}) doesn't match"
    dates, err, spans = _find_dates(text, ref)
    if err:
        return None, f"{seen}, but {err}"
    if len(dates) > 1:
        return None, f"{seen}, but more than one date was said"
    if dates and next(iter(dates)) != day:
        return None, f"{seen}, but that doesn't match the date said"
    rel = _relative_mismatch(text, day, ref)
    if rel:
        return None, f"{seen}, but {rel}"

    window, reason, kind, bare = _parse_time(_mask(text, spans), day, tz)
    if kind == "bad":
        return None, reason
    if raw_time in (None, ""):
        if window:
            return window, None
        return None, "no exact time was given" + (" (needs am/pm)" if kind == "bare" else "")
    t = _HHMM.fullmatch(raw_time.strip()) if isinstance(raw_time, str) else None
    if not t:
        return None, "the AI's resolved time is not a valid time"
    hm = (int(t.group(1)), int(t.group(2)))
    start = datetime(day.year, day.month, day.day, *hm, tzinfo=tz)
    seen_t = f"the AI read the time as {_fmt_time(start)}"
    if kind == "exact":
        if (window[0].hour, window[0].minute) != hm:
            return None, f"{seen_t}, which doesn't match the time said"
        return window, None
    if kind == "daypart":
        if not window[0] <= start < window[1]:
            return None, f"{seen_t}, which is outside the part of the day said"
        return (start, start + timedelta(minutes=_TASK_MINUTES)), None
    if kind == "bare":
        if (hm[0] % 12, hm[1]) != (bare[0] % 12, bare[1]):
            return None, f"{seen_t}, which doesn't match the hour said"
        return (start, start + timedelta(minutes=_TASK_MINUTES)), None
    return None, f"{seen_t}, but no time was said"


# --- Comment text ----------------------------------------------------------------

def _not_mentioned(extraction):
    """Checklist items the extraction left null/unknown: flag, don't fabricate."""
    sales = _dict(extraction.get("sales"))
    scope = _dict(extraction.get("scope"))
    ready = _dict(extraction.get("readiness"))
    ra = _dict(extraction.get("return_appointment"))
    out = []
    if _num(sales.get("close_score_1_10"), 1, 10) is None:
        out.append("Close score (1-10)")
    if _num(sales.get("likelihood_percent"), 0, 100) is None:
        out.append("Likelihood %")
    if not (_txt(sales.get("budget_raw")) or _money(sales.get("budget_low"))
            or _money(sales.get("budget_high"))):
        out.append("Budget")
    if _yes_no(sales.get("waiting_on_financing")) is None:
        out.append("Financing")
    if not _txt(sales.get("concerns")):
        out.append("Concerns")
    if not _txt(scope.get("project_vision")):
        out.append("Project vision")
    for key, label in (("structural_changes", "Structural changes"),
                       ("plumbing_changes", "Plumbing"), ("electrical_changes", "Electrical"),
                       ("lighting_changes", "Lighting")):
        if _yes_no(scope.get(key)) is None:
            out.append(label)
    if not _txt(scope.get("style")):
        out.append("Style")
    if extraction.get("project_type") == "kitchen":
        appl = _dict(scope.get("appliances"))
        unknown = [k for k in ("refrigerator", "range", "dishwasher", "microwave", "hood")
                   if appl.get(k) not in ("new", "reinstall", "none")]
        if unknown:
            out.append("Appliances: " + ", ".join(unknown))
    if not _txt(ready.get("time_frame")):
        out.append("Time frame")
    if not _txt(ready.get("thinking_duration")):
        out.append("How long they've been thinking about it")
    if not _txt(ready.get("work_done_so_far")):
        out.append("Work done so far (plans, products)")
    if ra.get("scheduled") not in (True, False, "true", "false", "True", "False"):
        out.append("Return appointment")
    return out


def _admin_link_line(job, cfg):
    """"Full transcript and details: <ADMIN_BASE_URL>/#admin/<id>", or None when
    ADMIN_BASE_URL is unset. Bounded by _MAX_LINK_CHARS (review-log F-45: an
    oversized ADMIN_BASE_URL / id must not push a FieldPulse text past its
    limit; a cut URL would be a broken link, so it falls back to plain text)."""
    if not cfg["admin_base_url"]:
        return None
    job_id = str(job.get("id") or "")
    link = f"Full transcript and details: {cfg['admin_base_url']}/#admin/{job_id}"
    if len(link) > _MAX_LINK_CHARS:
        ref = f" (consultation {job_id})" if job_id and len(job_id) <= 64 else ""
        link = f"Full transcript and details: in the consultation tool{ref}."
    return link


def build_comment_text(job, extraction, task_window, task_reason, cfg):
    """Plain text for Mike's FieldPulse Comments tab. Capped at MAX_COMMENT_CHARS
    (the body is trimmed at a line break, with a note; the footer is kept)."""
    ex = _dict(extraction)
    tz = cfg["tz"]
    sales = _dict(ex.get("sales"))
    scope = _dict(ex.get("scope"))
    ready = _dict(ex.get("readiness"))
    ra = _dict(ex.get("return_appointment"))
    project = ex.get("project_type") if ex.get("project_type") in ("kitchen", "bath") else None

    lines = [f"AI consultation summary — {_fmt_day(_consultation_day(job, tz))}"]
    lines.append(f"{project.capitalize()} consultation, captured by Voice Consultation Capture."
                 if project else "Captured by Voice Consultation Capture.")
    lines += ["", "SUMMARY", _txt(ex.get("notes_summary"), 2000) or "(No summary was produced.)"]

    sales_lines = []
    score = _num(sales.get("close_score_1_10"), 1, 10)
    if score is not None:
        sales_lines.append(f"- Close score: {score}/10")
    pct = _num(sales.get("likelihood_percent"), 0, 100)
    if pct is not None:
        sales_lines.append(f"- Likelihood: {pct}%")
    lo, hi = _money(sales.get("budget_low")), _money(sales.get("budget_high"))
    rng = f"{lo}–{hi}" if lo and hi else (f"from {lo}" if lo else (f"up to {hi}" if hi else None))
    raw = _txt(sales.get("budget_raw"), 300)
    if rng or raw:
        sales_lines.append("- Budget: " + " ".join(
            p for p in (rng, f'("{raw}")' if rng and raw else raw) if p))
    fin = _yes_no(sales.get("waiting_on_financing"))
    if fin:
        detail = _txt(sales.get("financing_details"), 300)
        sales_lines.append(("- Waiting on financing" if fin == "yes" else
                            "- Not waiting on financing") + (f": {detail}" if detail else ""))
    v = _txt(sales.get("concerns"))
    if v:
        sales_lines.append(f"- Concerns: {v}")
    if sales_lines:
        lines += ["", "SALES READ"] + sales_lines

    scope_lines = []
    v = _txt(scope.get("project_vision"))
    if v:
        scope_lines.append(f"- Vision: {v}")
    for key, det, label in (("structural_changes", "structural_details", "Structural"),
                            ("plumbing_changes", "plumbing_details", "Plumbing"),
                            ("electrical_changes", "electrical_details", "Electrical"),
                            ("lighting_changes", "lighting_details", "Lighting")):
        yn = _yes_no(scope.get(key))
        if yn:
            d = _txt(scope.get(det), 300)
            scope_lines.append(f"- {label}: {'changes wanted' if yn == 'yes' else 'no changes'}"
                               + (f" ({d})" if d else ""))
    appl = _dict(scope.get("appliances")) if project == "kitchen" else {}
    new = [k for k in ("refrigerator", "range", "dishwasher", "microwave", "hood")
           if appl.get(k) == "new"]
    keep = [k for k in ("refrigerator", "range", "dishwasher", "microwave", "hood")
            if appl.get(k) == "reinstall"]
    if new or keep:
        scope_lines.append("- Appliances: " + "; ".join(
            p for p in (("new " + ", ".join(new)) if new else None,
                        ("reinstall " + ", ".join(keep)) if keep else None) if p))
    other = _txt(appl.get("other"), 200)
    if other:
        scope_lines.append(f"- Other appliances: {other}")
    v = _txt(scope.get("style"))
    if v:
        scope_lines.append(f"- Style: {v}")
    if scope_lines:
        lines += ["", "SCOPE HIGHLIGHTS"] + scope_lines

    time_lines = []
    for key, label in (("time_frame", "Time frame"),
                       ("thinking_duration", "Thinking about it for"),
                       ("work_done_so_far", "Done so far")):
        v = _txt(ready.get(key))
        if v:
            time_lines.append(f"- {label}: {v}")
    if time_lines:
        lines += ["", "TIMELINE"] + time_lines

    lines += ["", "RETURN APPOINTMENT"]
    said = _txt(ra.get("details"), 300)
    resolved = ra.get("resolved_date") not in (None, "")
    if task_window:
        how = ("worked out from what was said and the consultation date; "
               if resolved else "")
        lines.append(f"- {_fmt_window(*task_window)} ({how}a FieldPulse task is created for it)")
        if said:
            lines.append(f'- As said: "{said}"')
    elif ra.get("scheduled") in (True, "true", "True"):
        lines.append(f'- Scheduled: "{said}"' if said else "- Scheduled, but no date or time was captured.")
        lines.append(f"- No FieldPulse task was created: {task_reason}. Please add it by hand.")
    elif ra.get("scheduled") in (False, "false", "False"):
        lines.append("- Not scheduled.")
    else:
        lines.append("- Not mentioned.")

    missing = _not_mentioned(ex)
    if missing:
        lines += ["", "NOT MENTIONED IN THE CONSULTATION"] + [f"- {m}" for m in missing]
    raw_flags = ex.get("flags") if isinstance(ex.get("flags"), list) else []
    flags = [f for f in (_txt(x, 300) for x in raw_flags) if f]
    if flags:
        lines += ["", "AI FLAGS"] + [f"- {f}" for f in flags[:20]]

    footer = ["", "Written by AI from the consultation. Please double-check before acting on it."]
    link = _admin_link_line(job, cfg)
    if link:
        footer.append(link)
    footer_text = "\n" + "\n".join(footer)        # blank line before the footer

    body = "\n".join(lines)
    budget = MAX_COMMENT_CHARS - len(footer_text)
    if len(body) > budget:
        note = "\n\n[Trimmed to fit. The full summary is kept in the consultation tool.]"
        cut = body[: max(0, budget - len(note))]
        if "\n" in cut:
            cut = cut[: cut.rfind("\n")]
        body = cut.rstrip() + note
    # The footer is bounded above, so this never cuts in practice; it makes the
    # FieldPulse length limit a guarantee for every input.
    return (body + footer_text)[:MAX_COMMENT_CHARS]


# --- Material list (draft) --------------------------------------------------------

def _material_quantity(value):
    """The quantity as said: a positive number, else None (never guessed)."""
    return _num(value, 1e-9, 1_000_000)


def _material_entries(extraction):
    """-> (entries, skip_reason). entries: [{area, item, details, quantity, unit}]
    with a usable item name. Old extractions (no `materials` key) and anything
    that isn't a list are 'not captured'; nothing usable -> 'No materials mentioned'."""
    if "materials" in extraction and extraction["materials"] is None:
        return [], _MATERIALS_UNREADABLE              # extractor saw a malformed list (F-64)
    raw = extraction.get("materials")
    if not isinstance(raw, list):
        return [], _MATERIALS_NOT_CAPTURED
    out = []
    for m in raw:
        m = _dict(m)
        item = _txt(m.get("item"), _MATERIAL_TITLE_CHARS)
        if not item:
            continue
        qty = _material_quantity(m.get("quantity"))
        out.append({
            "area": _txt(m.get("area"), _MATERIAL_TITLE_CHARS),
            "item": item,
            "details": _txt(m.get("details"), _MATERIAL_DESC_CHARS),
            "quantity": qty,
            "unit": _txt(m.get("unit"), _MATERIAL_UNIT_CHARS) if qty is not None else None,
            "catalog": _catalog_item(m.get("catalog_item")),
        })
    if not out:
        return [], _NO_MATERIALS
    return out, None


def _catalog_item(value):
    """The stored catalog match ({id, name, type, unit_price, unit_cost}, set by
    extractor.match_catalog_items) if usable, else None (-> placeholder line)."""
    c = _dict(value)
    cid, name = _int_id(c.get("id")), _txt(c.get("name"), _MATERIAL_TITLE_CHARS)
    if cid is None or not name:
        return None
    return {"id": cid, "name": name,
            "type": c.get("type") if c.get("type") in ("product", "service") else "product",
            "unit_price": _num(c.get("unit_price"), 0, 10_000_000),
            "unit_cost": _num(c.get("unit_cost"), 0, 10_000_000)}


def _sentence(text):
    return text if text[-1] in ".!?…" else text + "."


def _material_line(entry, item_id, prices=False):
    """One draft line. Matched to the catalog: that item (its name, type and, when
    `prices`, its default price/cost), the spoken words in the description.
    Unmatched: the placeholder `item_id`, the spoken item as the title, price 0."""
    cat = entry["catalog"]
    if cat:
        said = entry["item"] + (f": {entry['details']}" if entry["details"] else "")
    else:
        said = entry["details"]
    desc = " ".join(p for p in (
        said and _sentence(said),
        "Quantity not mentioned." if entry["quantity"] is None else None) if p)
    # "id": None on lines and groupings: FieldPulse reads $x["id"] without a default
    # (HTTP 400 'Undefined array key "id"' when absent); null means "create new".
    line = {
        "id": None,
        "item_id": cat["id"] if cat else item_id,
        "title": cat["name"] if cat else entry["item"],
        "quantity": entry["quantity"] if entry["quantity"] is not None else 1,
        "unit_price": (cat["unit_price"] or 0) if cat and prices else 0,
        "unit_cost": (cat["unit_cost"] or 0) if cat and prices else 0,
        "type": cat["type"] if cat else "product",
    }
    if desc:
        line["description"] = desc[:_MATERIAL_DESC_CHARS]
    if entry["unit"]:
        # Only with a said quantity: "1 sq ft" from a default 1 would be invented.
        line["unit_measure"] = entry["unit"]
    return line


def build_material_list(job, extraction, cfg):
    """-> (request body, item count) for a DRAFT material list, or (None, reason).
    One grouping per area in the order first mentioned ("Other" last), capped at
    _MAX_MATERIAL_LINES lines / _MAX_MATERIAL_GROUPS groups. Lines matched to the
    item catalog use that item; the rest use the placeholder item (price 0) and are
    left out (counted in the notes) when FIELDPULSE_MATERIAL_ITEM_ID is unset."""
    entries, reason = _material_entries(_dict(extraction))
    if reason:
        return None, reason
    placeholder = cfg.get("material_item_id")
    all_count = len(entries)
    if not placeholder:
        entries = [e for e in entries if e["catalog"]]
        if not entries:
            return None, (f"{MATERIAL_ITEM_MISSING} and no material matched the FieldPulse "
                          f"item list (FieldPulse needs an item on every line)")
    dropped = all_count - len(entries)
    prices = bool(cfg.get("material_catalog_prices", True))
    groups = {}                                     # area key -> (title, [lines])
    kept = 0
    for e in entries:
        if kept >= _MAX_MATERIAL_LINES:
            break
        title = e["area"] or _OTHER_AREA
        key = title.casefold()
        if key not in groups:
            if len(groups) >= _MAX_MATERIAL_GROUPS:
                title, key = _OTHER_AREA, _OTHER_AREA.casefold()
            groups.setdefault(key, (title, []))
        groups[key][1].append(_material_line(e, placeholder, prices))
        kept += 1
    other = groups.pop(_OTHER_AREA.casefold(), None)
    ordered = list(groups.values()) + ([other] if other else [])
    groupings = [{
        "id": None,
        "order_number": i,
        "title": title[:_MATERIAL_TITLE_CHARS],
        "type": "group",
        "component_visibility": "all",
        "price_visibility": "all",
        "line_items": lines,
    } for i, (title, lines) in enumerate(ordered, start=1)]

    matched = sum(1 for e in entries[:kept] if e["catalog"])
    notes = (f"Draft from the consultation recording on "
             f"{_fmt_day(_consultation_day(job, cfg['tz']))}. Materials as discussed; "
             f"prices and quantities to be confirmed by the office.")
    if matched:
        notes += (f" {matched} of {kept} line{'' if kept == 1 else 's'} matched to the item "
                  f"list" + (" (its default prices)" if prices else "") + "; the rest use "
                  f"the placeholder item, price 0.")
    if dropped:
        notes += (f" {dropped} material{' was' if dropped == 1 else 's were'} not matched to "
                  f"the item list and left out (no placeholder item is set); see the "
                  f"consultation tool.")
    if len(entries) > kept:
        notes += (f" Only the first {kept} of {len(entries)} materials are listed; "
                  f"the rest are in the consultation tool.")
    link = _admin_link_line(job, cfg)
    if link:
        notes += "\n" + link
    body = {
        "customer_id": _int_id(job.get("customer_id")),
        "is_template": False,
        "title": f"Consultation materials (draft): {customer_name(job)}"[:_MATERIAL_TITLE_CHARS],
        "notes": notes[:_MATERIAL_NOTES_CHARS],
        "groupings": groupings,
    }
    return body, kept


# --- Plan ----------------------------------------------------------------------------

def build_plan(job, extraction, cfg):
    """The exact requests for this consultation, as a list of steps:
    {"step", "request": {method, path, body} | None, "skip_reason", "description",
     "window"}. Pure: no I/O."""
    cid = _int_id(job.get("customer_id"))
    tz = cfg["tz"]
    ex = _dict(extraction)
    ref = _consultation_day(job, tz)
    window, reason = parse_return_appointment(ex.get("return_appointment"), ref, tz)
    name = customer_name(job)

    text = build_comment_text(job, ex, window, reason, cfg)
    steps = [{
        "step": "comment",
        "request": {"method": "POST", "path": "/comments", "body": {
            "commentable_type": cfg["commentable_type"],
            "commentable_id": cid,
            "text": text,
        }},
        "skip_reason": None,
        "description": f"Add a comment to {name}",
        "window": None,
    }]

    if window:
        start, end = window
        said = _txt(_dict(ex.get("return_appointment")).get("details"), 300)
        project = ex.get("project_type") if ex.get("project_type") in ("kitchen", "bath") else None
        notes = (f"Return presentation appointment set during the consultation on "
                 f"{_fmt_day(ref)}: {_fmt_window(start, end)}."
                 + (f' Customer said: "{said}".' if said else "")
                 + " Created by Voice Consultation Capture (AI). Unassigned.")
        body = {
            "customer_id": cid,
            "type": "task",
            "job_type": _TASK_JOB_TYPE,
            "subtitle": (f"{project.capitalize()} — return appointment" if project
                         else "Return appointment"),
            "status": 1,
            "billing": 1,
            "start_time": int(start.timestamp()),
            "end_time": int(end.timestamp()),
            "notes": notes,
        }
        if cfg["tag_id"] is not None:
            body["tags"] = [cfg["tag_id"]]          # UNVERIFIED write shape
        steps.append({
            "step": "return_task",
            "request": {"method": "POST", "path": "/jobs", "body": body},
            "skip_reason": None,
            "description": f"Create a task for {_fmt_window(start, end)}",
            "window": window,
        })
    else:
        steps.append({
            "step": "return_task",
            "request": None,
            "skip_reason": reason,
            "description": f"No task: {reason}",
            "window": None,
        })

    material, info = build_material_list(job, ex, cfg)
    if material:
        n_groups = len(material["groupings"])
        steps.append({
            "step": _MATERIAL_STEP,
            # Plural: the docs say /material-list, but the API only routes /material-lists
            # (the singular path answers 403 "Missing Authentication Token").
            "request": {"method": "POST", "path": "/material-lists", "body": material},
            "skip_reason": None,
            "description": (f"Create a draft material list for {name} ({info} item"
                            f"{'' if info == 1 else 's'} in {n_groups} group"
                            f"{'' if n_groups == 1 else 's'})"),
            "window": None,
            "items": info,
        })
    else:
        steps.append({
            "step": _MATERIAL_STEP,
            "request": None,
            "skip_reason": info,
            "description": f"No material list: {info}",
            "window": None,
            "items": 0,
        })
    return steps


# --- Transport --------------------------------------------------------------------------

class _NotDelivered(Exception):
    """The request certainly did not reach FieldPulse (safe to retry)."""


class _OutcomeUnknown(Exception):
    """The request may have reached FieldPulse (never auto-retry)."""


# The only PUTs _send makes: replacing OUR vendor material list (stage P2). The same path is
# the only GET it makes (F-88): reading that list's header after a failed PUT. (E6: the cart
# flow's estimate reads / PUT go through _fill_http, never _send.)
_VENDOR_PUT_PATH = re.compile(r"/material-lists/[1-9][0-9]{0,17}")


def _send(request, cfg):
    """POST (or PUT / body-less GET of our own vendor list) to the real FieldPulse write
    target. Returns (http_status, parsed JSON or text). Only reachable through the
    send gate."""
    if cfg["mode"] not in SEND_MODES or not cfg["base_url"] or not cfg["api_key"]:
        raise _NotDelivered("send refused: not in a send mode")   # belt and braces
    method = request["method"]
    ours = bool(_VENDOR_PUT_PATH.fullmatch(request["path"]))
    if not (method == "POST" or (method == "PUT" and ours)
            or (method == "GET" and ours and request.get("body") is None)):
        raise _NotDelivered("only POST (and PUT / GET of our own list) is used")
    import requests  # local import: dry_run/off never touch the HTTP stack
    headers = {"x-api-key": cfg["api_key"], "Accept": "application/json"}
    try:
        if method == "GET":
            resp = requests.get(cfg["base_url"] + request["path"], headers=headers,
                                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT),
                                allow_redirects=False)
        else:
            resp = (requests.post if method == "POST" else requests.put)(
                cfg["base_url"] + request["path"],
                json=request["body"],
                headers={**headers, "Content-Type": "application/json"},
                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT),
                allow_redirects=False,
            )
    except requests.ConnectTimeout as exc:
        raise _NotDelivered(f"connect timeout: {type(exc).__name__}") from None
    except requests.RequestException as exc:
        # Could have been sent (read timeout, reset mid-response): never re-send.
        raise _OutcomeUnknown(f"{type(exc).__name__}: no response") from None
    try:
        payload = resp.json()
    except ValueError:
        payload = resp.text[:_RESPONSE_CHARS]
    return resp.status_code, payload


def _record_id(payload):
    """New record id from the wrapper, read defensively (doc §1)."""
    if not isinstance(payload, dict):
        return None
    for holder in (payload.get("response"), payload, payload.get("data")):
        if isinstance(holder, dict) and holder.get("id") not in (None, "", False):
            return str(holder["id"])
    return None


def _clip_response(status, payload):
    text = json.dumps(payload, default=str)
    if len(text) > _RESPONSE_CHARS:
        return {"http_status": status, "body_truncated": text[:_RESPONSE_CHARS]}
    return {"http_status": status, "body": payload}


def _error_text(status, payload):
    msg = None
    if isinstance(payload, dict):
        msg = payload.get("message") or payload.get("error_message") or payload.get("errors")
        if msg is None and payload.get("error") not in (None, False):
            msg = payload.get("error")
    elif isinstance(payload, str):
        msg = payload
    msg = json.dumps(msg, default=str) if not isinstance(msg, str) and msg is not None else msg
    return f"HTTP {status}" + (f": {msg[:300]}" if msg else "")


# --- Store (jobs.py owns the SQL) --------------------------------------------------------

_STORE = None   # tests inject a fake with the same four functions


def _store():
    if _STORE is not None:
        return _STORE
    import jobs
    return jobs


# --- Entry point ----------------------------------------------------------------------------

def sync_consultation(job, extraction, manual=False):
    """Plan, record, and (only when the env allows) send this consultation's
    FieldPulse writes. NEVER raises: any problem becomes status "failed" in the
    returned summary, and the consultation itself stays saved. `manual=True`
    is the admin's explicit send: it may release held dry-run steps, but only
    if the mode gate allows sending (see module docstring)."""
    try:
        out = _sync(job, extraction, manual)
    except Exception as exc:  # noqa: BLE001 — the write must never fail the job
        logger.exception("[%s] FieldPulse sync crashed", job.get("id"))
        report(exc, "FieldPulse sync crashed", job_id=job.get("id"), manual=manual)
        out = {"status": "failed", "mode": None,
                "message": "FieldPulse sync hit an internal error. Nothing more was sent. "
                           "The consultation is saved.",
                "error": f"{type(exc).__name__}: {str(exc)[:300]}", "steps": []}
    if manual:
        out["manual"] = True
    return out


def _not_sent_reason(cfg, why):
    """Plain reason for a manual send that the gate refused."""
    if cfg["mode"] not in SEND_MODES:
        return f"write mode is {cfg['mode']}"
    return why


def _sync(job, extraction, manual=False):
    cfg = _config()
    job_id = job["id"]
    name = customer_name(job)
    base = {"mode": cfg["mode"], "customer_id": _int_id(job.get("customer_id")),
            "customer_name": name,
            "synced_at": datetime.now(timezone.utc).isoformat()}

    if cfg["mode"] == "off":
        logger.info("[%s] FieldPulse sync off", job_id)
        return {**base, "status": "off", "steps": [],
                "message": ("Not sent: write mode is off. Nothing was sent to FieldPulse."
                            if manual else
                            "FieldPulse sync is off. Nothing was sent to FieldPulse.")}

    cid = base["customer_id"]
    if cid is None:
        logger.info("[%s] no real FieldPulse customer id (%r): nothing planned",
                    job_id, job.get("customer_id"))
        return {**base, "status": "skipped", "steps": [],
                "message": "Nothing was sent to FieldPulse: this consultation isn't linked "
                           "to a FieldPulse customer."}

    plan = build_plan(job, extraction, cfg)
    allowed, why = _send_gate(cfg, cid)
    store = _store()
    if manual and allowed:
        # The explicit manual action: held dry-run steps may now be sent.
        store.release_held_fieldpulse_writes(job_id, cfg["mode"])
    max_attempts = _MANUAL_MAX_ATTEMPTS if manual else _MAX_ATTEMPTS
    existing = {r["step"]: r for r in store.list_fieldpulse_writes(job_id)}

    for step in plan:
        name_ = step["step"]
        prior = existing.get(name_)
        if prior and prior["status"] in ("succeeded", "sent"):
            continue                                 # never re-send
        if prior and prior.get("mode") == "dry_run" and cfg["mode"] != "dry_run":
            # Planned during a dry run: never sent (or rewritten) automatically
            # after the mode changes. Only an explicit manual send (stage 3
            # admin) may release it. jobs.py enforces the same rule in SQL.
            continue
        if step["skip_reason"]:
            store.record_fieldpulse_write(job_id, name_, "skipped", cfg["mode"],
                                          request=None, error=step["skip_reason"])
            continue
        if not allowed:
            status = "planned" if cfg["mode"] == "dry_run" else "skipped"
            store.record_fieldpulse_write(job_id, name_, status, cfg["mode"],
                                          request=step["request"],
                                          error=None if status == "planned" else why)
            continue
        store.record_fieldpulse_write(job_id, name_, "planned", cfg["mode"],
                                      request=step["request"], error=None)
        if not store.claim_fieldpulse_write(job_id, name_, max_attempts):
            continue                                 # someone else has it / out of attempts
        try:
            status_code, payload = _send(step["request"], cfg)
        except _NotDelivered as exc:
            store.finish_fieldpulse_write(job_id, name_, "failed", error=str(exc))
            report(message=f"FieldPulse {name_} not delivered", level="warning",
                   job_id=job_id, step=name_, mode=cfg["mode"], manual=manual)
            continue
        except _OutcomeUnknown as exc:
            report(message=f"FieldPulse {name_} sent, outcome unknown", level="warning",
                   job_id=job_id, step=name_, mode=cfg["mode"], manual=manual)
            store.finish_fieldpulse_write(
                job_id, name_, "sent",
                error=f"{exc}. It may or may not have been created; check FieldPulse "
                      f"before retrying (it will not be re-sent automatically).")
            continue
        ok = 200 <= status_code < 300 and not (isinstance(payload, dict)
                                               and payload.get("error") not in (None, False))
        rec = _record_id(payload) if ok else None
        store.finish_fieldpulse_write(
            job_id, name_, "succeeded" if ok else "failed",
            response=_clip_response(status_code, payload), record_id=rec,
            error=None if ok else _error_text(status_code, payload))
        logger.info("[%s] FieldPulse %s -> HTTP %s (%s)", job_id, name_, status_code,
                    "ok" if ok else "failed")
        if not ok:
            # Fixed text + tags only: FieldPulse's error body may echo customer data.
            report(message=f"FieldPulse {name_} failed (HTTP {status_code})", level="warning",
                   job_id=job_id, step=name_, http_status=status_code, mode=cfg["mode"],
                   manual=manual)

    rows = {r["step"]: r for r in store.list_fieldpulse_writes(job_id)}
    out = _summarize(base, cfg, plan, rows, allowed, why)
    if manual and not allowed:
        out["message"] = (f"Not sent: {_not_sent_reason(cfg, why)}. "
                          "Nothing was sent to FieldPulse.")
    return out


def material_config_gap(step_or_row):
    """True for a material_list step/row skipped only because no placeholder item
    is configured (re-sendable once FIELDPULSE_MATERIAL_ITEM_ID is set)."""
    s = _dict(step_or_row)
    return (s.get("step") == _MATERIAL_STEP and s.get("status") == "skipped"
            and isinstance(s.get("error"), str) and s["error"].startswith(MATERIAL_ITEM_MISSING))


def _summarize(base, cfg, plan, rows, allowed, why):
    name = base["customer_name"]
    steps = []
    for step in plan:
        row = rows.get(step["step"]) or {}
        status = row.get("status") or ("skipped" if step["skip_reason"] else "planned")
        error = row.get("error")
        if (cfg["mode"] != "dry_run" and row.get("mode") == "dry_run"
                and status in ("planned", "failed")):
            status, error = "held", _HELD_REASON
        steps.append({
            "step": step["step"],
            "status": status,
            "description": step["description"],
            "record_id": row.get("fieldpulse_record_id"),
            "error": error,
            "attempts": row.get("attempts", 0),
        })
    comment = next(s for s in plan if s["step"] == "comment")
    task = next(s for s in plan if s["step"] == "return_task")
    when = _fmt_window(*task["window"]) if task["window"] else None
    no_task = f" No task: {task['skip_reason']}." if task["skip_reason"] else ""
    mat = next((s for s in plan if s["step"] == _MATERIAL_STEP), None)
    n_mat = mat["items"] if mat and mat["request"] else 0
    mat_text = f"draft material list ({n_mat} item{'' if n_mat == 1 else 's'})"

    # A material list skipped only for the missing placeholder env var is owed, not
    # decided: in an allowed send it keeps the result partial so Retry is offered.
    active = [s for s in steps if s["status"] != "skipped" or s["step"] == "comment"
              or (allowed and material_config_gap(s))]
    if cfg["mode"] == "dry_run":
        status = "dry_run"
        message = (f"Dry run: nothing sent to FieldPulse yet. Would add a comment to {name}"
                   + (f" and create a task for {when}." if when else ".") + no_task
                   + (f" Would also create a {mat_text}." if n_mat else ""))
    elif not allowed:
        status = "blocked"
        message = f"Nothing was sent to FieldPulse ({why})."
    else:
        done = [s for s in active if s["status"] == "succeeded"]
        held = [s for s in active if s["status"] == "held"]
        if held and not done and all(s in held or material_config_gap(s) for s in active):
            status = "blocked"
            message = f"Nothing was sent to FieldPulse: {_HELD_REASON}."
        elif len(done) == len(active):
            status = "succeeded"
            message = (f"Added a comment to {name}"
                       + (f" and created a task for {when}" if when else "")
                       + " in FieldPulse." + no_task
                       + (f" Created a {mat_text}." if n_mat else ""))
        else:
            status = "partial" if done else "failed"
            bad = "; ".join(f"{s['step'].replace('_', ' ')}: {s['status']}"
                            + (f" ({s['error']})" if s["error"] else "")
                            for s in active if s["status"] != "succeeded")
            message = ("FieldPulse update " + ("partly failed" if done else "failed")
                       + f": {bad}. The consultation itself is saved.")
    return {**base, "status": status, "message": message, "steps": steps,
            "comment_text": comment["request"]["body"]["text"],
            "task_skipped_reason": task["skip_reason"]}


# --- Vendor materials list (stage P2) --------------------------------------------------
#
# sync_vendor_materials(customer_id, customer=None, documents=None, manual=False)
#
# ONE material list per customer, OURS: "Vendor materials: <name>", built from all the
# customer's read vendor documents (vendor_materials.build_material_list) and REPLACED
# whole on every update (PUT /material-lists/<id> with the full body replaces every
# grouping and line; verified on the test customer 2026-11-08). Same mode gate as
# consultations. Per-customer record: jobs.vendor_material_lists. One run = claim the
# lease, build, at most one PUT and/or one POST, finish. Two durable flags decide:
#
#   create_pending  set (and the old list id cleared) in ONE write right before every
#                   POST; cleared only when a POST answers with an id. While set, an
#                   automatic run never sends (no POST, no PUT): "Needs attention".
#                   Only the manual Send may POST again. Nothing else clears it.
#   held            set whenever the list is recorded in dry_run. While set, automatic
#                   runs (any mode) keep recording the preview but never send; only the
#                   manual Send releases it, after the mode / test-customer / config
#                   gates allowed the send (same contract as consultations).
#
#   - no stored list id -> POST /material-lists, store response.id
#   - stored id -> PUT the full body; PUT 404 -> (create_pending + id cleared) -> POST
#   - PUT answered non-2xx, not 404 (FieldPulse answers 500 for a list deleted in its UI,
#     F-88) -> ONE GET /material-lists/<id> (same write target): 404, `deleted_at` set or
#     another customer_id = gone -> the PUT 404 path; anything else -> 'failed', no POST
#   - a PUT with no answer is just 'failed': replacing again is harmless
#   - FIELDPULSE_MATERIAL_ITEM_ID unset -> 'needs_config' (every line needs an item_id)
#   - no read documents left -> an existing list is PUT empty ("No vendor documents");
#     nothing is ever DELETEd. Without a list: nothing to do.
#   - another run asked while the lease was taken -> the summary carries "follow_up";
#     the worker queues one more run (the request stays flagged in the DB until a
#     run claims it, so it is never lost).

VENDOR_LIST_PREFIX = "Vendor materials: "
VENDOR_PRICE_VISIBILITY = "group"        # Mike's sections hide item prices (visual check pending)
VENDOR_COMPONENT_VISIBILITY = "all"
VENDOR_NOT_LINKED = "This customer isn't linked to a FieldPulse customer"
VENDOR_NO_DOCUMENTS = "No vendor documents"
VENDOR_CREATE_PENDING = ("Needs attention: a create may not have finished. Check the customer's "
                         "material lists in FieldPulse (delete a duplicate 'Vendor materials' "
                         "list if there is one), then press Send.")
VENDOR_HELD = ("Held: this list was recorded during a dry run, so it is never sent "
               "automatically. Press Send to send it.")


def vendor_list_notes(document_count, notes):
    """The list's notes text (FieldPulse max 10000)."""
    head = (f"Built from {document_count} vendor document{'' if document_count == 1 else 's'} "
            "uploaded in the 3 Day app. Prices are from vendor documents; $0 = no price yet. "
            "This list is replaced on every update — edit Mike's own material list instead.")
    if not document_count:
        head += f"\n{VENDOR_NO_DOCUMENTS}."
    extra = [n for n in notes or [] if isinstance(n, str) and n]
    return "\n".join([head] + extra)[:_MATERIAL_NOTES_CHARS]


def _removed_items(store, customer_id):
    """O3: the item keys the user removed for this customer (left out of the list and of the
    estimate fill). F-149: a failed read RAISES (never "nothing removed")."""
    # The error propagates: the sync stops before any FieldPulse request (its lease / list
    # state are kept by the _sync_vendor exception path). Only an absent row is empty.
    return list((store.get_customer_fill(str(customer_id)) or {}).get("removed_items") or [])


def build_vendor_list_body(customer_id, name, built, item_id):
    """The full POST/PUT body for OUR vendor list from build_material_list's output."""
    groupings = []
    for i, section in enumerate(built["sections"], start=1):
        lines = []
        for ln in section["lines"]:
            line = {"id": None, "item_id": item_id,
                    "title": ln["title"][:_MATERIAL_TITLE_CHARS],
                    "quantity": ln["quantity"], "unit_price": ln["unit_price"],
                    "unit_cost": ln["unit_price"], "type": "product"}
            if ln.get("sku"):
                line["sku"] = ln["sku"][:_MATERIAL_TITLE_CHARS]
            if ln.get("description"):
                line["description"] = ln["description"][:_MATERIAL_DESC_CHARS]
            lines.append(line)
        groupings.append({"id": None, "order_number": i,
                          "title": section["vendor"][:_MATERIAL_TITLE_CHARS], "type": "group",
                          "component_visibility": VENDOR_COMPONENT_VISIBILITY,
                          "price_visibility": VENDOR_PRICE_VISIBILITY, "line_items": lines})
    return {"customer_id": customer_id, "is_template": False,
            "title": (VENDOR_LIST_PREFIX + name)[:_MATERIAL_TITLE_CHARS],
            "notes": vendor_list_notes(built["document_count"], built["notes"]),
            "groupings": groupings}


def sync_vendor_materials(customer_id, customer=None, documents=None, manual=False):
    """Build and (when the mode allows) send this customer's combined vendor list.
    `documents`: the customer's vendor_documents rows; None (the worker) = loaded
    under the per-customer lease, so a run always sees every finished document.
    NEVER raises; returns a summary {status, message, ..., follow_up?}."""
    try:
        out = _sync_vendor(str(customer_id), customer, documents, manual)
    except Exception as exc:  # noqa: BLE001 — never fails the document
        logger.exception("[%s] vendor material sync crashed", customer_id)
        report(exc, "Vendor material sync crashed", manual=manual)
        out = {"status": "failed", "mode": None, "customer_id": str(customer_id),
               "message": "The vendor material list update hit an internal error. "
                          "The documents are saved."}
    out.setdefault("manual", bool(manual))
    return out


def _sync_vendor(cid, customer, documents, manual):
    cfg = _config()
    if cfg["mode"] == "off":
        return {"status": "off", "mode": "off", "customer_id": cid,
                "message": "FieldPulse sync is off. Nothing was sent to FieldPulse."}
    store = _store()
    row = store.claim_vendor_material_list(cid, manual)
    if row is None:
        return {"status": "queued", "mode": cfg["mode"], "customer_id": cid,
                "message": "Another update for this customer is running; it will run again "
                           "with the latest documents."}
    manual = manual or bool(row.get("resync_manual"))    # a flagged manual request is ours now
    try:
        docs = documents if documents is not None else store.list_customer_vendor_documents(cid)
        record, summary = _vendor_attempt(cfg, cid, customer, docs, row, manual)
    except Exception:
        # Release the lease (flags untouched: create_pending / held / list id kept).
        store.finish_vendor_material_list(cid, "failed", mode=cfg["mode"],
                                          error="Internal error while building or sending")
        raise
    again, again_manual = store.finish_vendor_material_list(cid, **record)
    summary["manual"] = manual
    if again:
        summary["follow_up"] = {"manual": again_manual}
    return summary


def _latest_customer(docs):
    for d in reversed(docs or []):
        if isinstance(d, dict) and isinstance(d.get("customer"), dict):
            return d["customer"]
    return None


def _vendor_attempt(cfg, cid, customer, docs, row, manual):
    """One build + (maybe) send. -> (finish_vendor_material_list kwargs, summary).
    Never touches create_pending except through a POST (mark before, clear on an id)."""
    int_cid = _int_id(cid)
    name = customer_name({"customer": customer or _latest_customer(docs), "customer_id": cid})
    built = vendor_materials.build_material_list(docs, _removed_items(_store(), cid))
    list_id = row.get("fieldpulse_list_id")
    pending = bool(row.get("create_pending"))
    held = bool(row.get("held"))
    now = datetime.now(timezone.utc).isoformat()
    mode = cfg["mode"]
    extra = {}                       # held / create_pending / list_id changes for finish
    sent_id = [list_id]

    def done(status, message, request=None, response=None, error=None, http_status=None):
        record = {"status": status, "mode": mode, "request": request, "response": response,
                  "error": error, **extra,
                  "history_entry": {"at": now, "mode": mode, "status": status,
                                    "manual": bool(manual),
                                    "method": request and request.get("method"),
                                    "path": request and request.get("path"),
                                    "http_status": http_status,
                                    "error": error[:300] if error else None}}
        summary = {"status": status, "mode": mode, "customer_id": cid, "message": message,
                   "list_id": sent_id[0], "document_count": built["document_count"],
                   "line_count": built["line_count"], "error": error}
        return record, summary

    if int_cid is None:
        return done("skipped", f"Not sent: {VENDOR_NOT_LINKED}.", error=VENDOR_NOT_LINKED)
    item_id = cfg.get("material_item_id")
    if not item_id:
        err = f"{MATERIAL_ITEM_MISSING} (FieldPulse needs an item on every line)"
        return done("needs_config", f"Not sent: {err}.", error=err)
    if not built["document_count"] and not list_id:
        return done("skipped", f"Nothing to send: {VENDOR_NO_DOCUMENTS.lower()} read yet.",
                    error=VENDOR_NO_DOCUMENTS)

    body = build_vendor_list_body(int_cid, name, built, item_id)
    post = {"method": "POST", "path": "/material-lists", "body": body}
    request = ({"method": "PUT", "path": f"/material-lists/{int(list_id)}", "body": body}
               if list_id else post)
    stamp = {"mode": mode, "at": now}

    if mode == "dry_run":
        extra["held"] = True
        verb = "replace the list" if list_id else "create a list"
        return done("dry_run", f"Dry run: nothing sent to FieldPulse. Would {verb} with "
                    f"{built['line_count']} line{'' if built['line_count'] == 1 else 's'}.",
                    request={**request, **stamp})
    allowed, why = _send_gate(cfg, int_cid)
    if not allowed:
        return done("skipped", f"Not sent: {_not_sent_reason(cfg, why)}.",
                    request={**request, **stamp}, error=why)
    if not manual and held:
        return done("held", VENDOR_HELD, request={**request, **stamp}, error=VENDOR_HELD)
    if not manual and pending:
        return done("unknown", VENDOR_CREATE_PENDING, request={**request, **stamp},
                    response=row.get("last_response"), error=VENDOR_CREATE_PENDING)
    if held:
        extra["held"] = False        # the explicit manual Send releases the dry-run hold

    status_code, payload, err = _vendor_send(cid, request, cfg, manual)
    if (request["method"] == "PUT" and status_code is not None and status_code != 404
            and not 200 <= status_code < 300
            and _vendor_list_gone(cid, list_id, int_cid, cfg)):
        status_code = 404            # F-88: deleted in FieldPulse (PUT answers 500) = gone
    if request["method"] == "PUT" and status_code == 404:
        logger.info("[%s] vendor list %s gone in FieldPulse (404): creating a new one",
                    cid, list_id)
        request = post               # _vendor_send marks create_pending + clears the id first
        sent_id[0] = None
        status_code, payload, err = _vendor_send(cid, request, cfg, manual)
    response = _clip_response(status_code, payload) if status_code is not None else None
    req = {**request, **stamp}

    if request["method"] == "PUT":
        if err:
            return done("failed", "FieldPulse update failed"
                        + (" (no answer)" if err == "unknown" else f": {err}")
                        + "; the list will be replaced on the next update.", request=req,
                        response=response, error="No answer from FieldPulse (PUT)"
                        if err == "unknown" else err, http_status=status_code)
        return done("sent", f"Replaced the vendor material list in FieldPulse "
                    f"({built['line_count']} lines).", request=req, response=response,
                    http_status=status_code)

    # A POST went out: create_pending stays set (and the id cleared) unless we got an id.
    sent_id[0] = None
    new_id = None if err else _int_id(_record_id(payload))
    if new_id is None:
        why_ = ("no answer" if err == "unknown" else err if err
                else "FieldPulse answered without a list id")
        return done("unknown" if err in ("unknown", None) else "failed",
                    f"Not confirmed ({why_}). {VENDOR_CREATE_PENDING}", request=req,
                    response=response, error=f"{why_}. {VENDOR_CREATE_PENDING}",
                    http_status=status_code)
    extra.update(list_id=new_id, create_pending=False)
    sent_id[0] = new_id
    return done("sent", f"Created the vendor material list in FieldPulse "
                f"({built['line_count']} lines).", request=req, response=response,
                http_status=status_code)


def _vendor_list_gone(cid, list_id, int_cid, cfg):
    return _record_gone(cid, f"/material-lists/{int(list_id)}", int_cid, cfg)


def _record_gone(cid, path, int_cid, cfg):
    """F-88: after a PUT of our vendor list failed with an answer (not 404),
    ONE read-only GET of that record's header through the same write target. True only on
    clear evidence: GET 404, or a 2xx header with `deleted_at` set (FieldPulse soft-deletes
    lists; a PUT on a deleted list answers 500; UNVERIFIED for estimates, same rule assumed)
    or another customer's `customer_id`. Anything else (live record, error, no answer, odd
    shape) -> False: keep 'failed', never risk a second record. Never raises."""
    list_id = path.rsplit("/", 1)[-1]
    try:
        status, payload = _send({"method": "GET", "path": path, "body": None}, cfg)
    except Exception as exc:  # noqa: BLE001 — _NotDelivered / _OutcomeUnknown / anything
        logger.info("[%s] record check: no answer (%s)", cid, type(exc).__name__)
        return False
    gone, why = False, "exists or unclear"
    if status == 404:
        gone, why = True, "not found"
    elif 200 <= status < 300 and isinstance(payload, dict) \
            and payload.get("error") in (None, False):
        header = payload.get("response") if isinstance(payload.get("response"), dict) \
            else payload
        owner = header.get("customer_id")
        if header.get("deleted_at") not in (None, "", False):
            gone, why = True, "deleted"
        elif _int_id(owner) is not None and _int_id(owner) != int_cid:
            gone, why = True, "another customer's list"
    logger.info("[%s] %s check: HTTP %s, %s", cid, path.split("/")[1] + "/" + list_id,
                status, why)
    return gone


def _vendor_send(cid, request, cfg, manual):
    """-> (http_status | None, payload, error | "unknown" | None). Before a POST:
    ONE write sets create_pending and clears the old list id (crash-safe)."""
    if request["method"] == "POST":
        _store().mark_vendor_material_list_sending(cid, request, cfg["mode"])
    try:
        status_code, payload = _send(request, cfg)
    except _NotDelivered as exc:
        report(message="FieldPulse vendor list not delivered", level="warning",
               step="vendor_list", mode=cfg["mode"], manual=manual)
        return None, None, str(exc)
    except _OutcomeUnknown:
        report(message="FieldPulse vendor list sent, outcome unknown", level="warning",
               step="vendor_list", mode=cfg["mode"], manual=manual)
        return None, None, "unknown"
    ok = 200 <= status_code < 300 and not (isinstance(payload, dict)
                                           and payload.get("error") not in (None, False))
    logger.info("[%s] FieldPulse vendor list %s -> HTTP %s", cid, request["method"], status_code)
    if ok:
        return status_code, payload, None
    if status_code != 404:
        report(message=f"FieldPulse vendor list failed (HTTP {status_code})", level="warning",
               step="vendor_list", http_status=status_code, mode=cfg["mode"], manual=manual)
    return status_code, payload, _error_text(status_code, payload)


# --- Ferguson cart -> FILL the customer's existing estimate (stage E6, 2026-11-22) ----------
#
# Replaces E4 (a NEW draft estimate + a material list per cart; Mike rejected it). The cart
# flow never POSTs anything any more: it only READS estimates (GET /estimates pages, GET
# /estimates/<id>) and REPLACES one estimate with a full-body PUT that changes nothing but
# the planned components' description and unit_cost ("my price"). Old E4 records stay
# readable on the cart (`fieldpulse`); jobs.cart_fieldpulse_slots is history only.
#
# fill_cart_estimate(user_id, cart_id, action, choices=None) -> summary  (never raises; the
# worker's fill_cart_estimate job). Actions:
#   plan   read-only: page GET /estimates, keep this customer's (filter here: FieldPulse
#          ignores customer_id), skip deleted / templates, pick the target
#          (estimate_fill.pick_target: one accepted, else one draft/open/sent, else the
#          user picks), GET it, build the plan (estimate_fill.build_plan), store it with the
#          estimate's updated_at as fingerprint. Nothing is written to FieldPulse.
#   apply  (the user pressed Apply, + their picks for ambiguous lines) through the mode gate
#          (FIELDPULSE_CART_WRITE_MODE, else FIELDPULSE_WRITE_MODE; dry_run = record the
#          exact PUT, send nothing; test_customer_only = the test customer only). Lease per
#          estimate. GET fresh; updated_at differs from the plan -> re-plan, NO write. Full
#          snapshot of the GET in Postgres BEFORE the PUT. PUT built from the fresh GET
#          (estimate_fill.build_put_body). After it: GET + estimate_fill.check_unchanged
#          (total, subtotal, every unit_price + quantity, status_id, estimate_accept_at, line
#          count); any difference -> the snapshot is PUT back automatically, Needs attention.
#   undo   GET; updated_at differs from the value right after our apply -> refused (edited
#          since; undo by hand). Else PUT the snapshot (same body builder) and verify.
# Reads and writes use FIELDPULSE_WRITE_BASE_URL / _API_KEY only (never FIELDPULSE_READ_*).

FILL_ACTIONS = ("plan", "apply", "undo")
CART_NOT_READ = ("This cart couldn't be read completely. Fix the project in Ferguson and "
                 "forward the cart again.")
FILL_NO_ITEMS = "This cart has no items."
FILL_NO_ESTIMATE = ("This customer has no estimate in FieldPulse yet. Make one from your "
                    "template, then press Check again.")
FILL_CHOOSE = "This customer has more than one estimate. Pick the one to fill."
FILL_STALE = "The estimate changed since the preview. Review again."
FILL_APPLIED = "Applied. Total checked: unchanged."
FILL_DRY_RUN = ("Dry run: nothing was changed in FieldPulse. The exact change is recorded "
                "(Details for troubleshooting).")
FILL_RESTORED = "FieldPulse changed the total; the estimate was restored."
FILL_RESTORED_OTHER = ("FieldPulse changed the estimate's prices or status; the estimate was "
                       "restored.")
FILL_NOT_RESTORED = ("FieldPulse changed the estimate's prices or status and it could NOT be "
                     "restored automatically. Fix it in FieldPulse: the original is saved "
                     "(Details for troubleshooting).")
FILL_NOT_CHECKED = ("The change was sent but the estimate couldn't be read back to check the "
                    "total. Open it in FieldPulse and check it.")
FILL_UNDO_EDITED = ("The estimate was edited after the app changed it, so the app won't undo it. "
                    "Fix it by hand in FieldPulse: the lines as they were before the app "
                    "changed them are below.")
FILL_EDITED_SINCE = ("The estimate was changed in FieldPulse after the app filled it, so Undo "
                     "is no longer offered. Fix it by hand if needed: the lines as they were "
                     "before the app changed them are below.")
# R6: the same two messages naming what changed (plain words, estimate_fill.content_changes).
FILL_UNDO_EDITED_WHAT = ("The estimate was edited after the app changed it ({what}), so the app "
                         "won't undo it. Fix it by hand in FieldPulse: the lines as they were "
                         "before the app changed them are below.")
FILL_EDITED_SINCE_WHAT = ("The estimate was changed in FieldPulse after the app filled it ({what}), "
                          "so Undo is no longer offered. Fix it by hand if needed: the lines as "
                          "they were before the app changed them are below.")
FILL_UNDO_GONE = ("The estimate is no longer in FieldPulse, so the app won't undo its change "
                  "and Undo is no longer offered.")
FILL_UNDONE = "Undone: the estimate is back to how it was before Apply."
# O3 (VERIFIED on AITEST 2026-11-29): a PUT makes FieldPulse fill an empty
# commission_recipient_id with the estimate's author, and a later PUT can't clear it. A
# difference ONLY in such fields (named in the Apply's side_changes) after Undo / restore is done.
FILL_UNDONE_KEPT = "Undone. FieldPulse kept the {what} it added on Apply."
FILL_RESTORED_KEPT = " FieldPulse kept the {what} it added."
FILL_COMMISSION_NOTE = "FieldPulse will set a commission recipient when the estimate is saved."
_FIELD_WORDS = {"commission_recipient_id": "commission recipient"}
FILL_UNDO_MISMATCH = ("Undo was sent, but the estimate doesn't match the saved copy exactly. "
                      "Check it in FieldPulse (the saved copy is in Details for troubleshooting).")
FILL_BUSY = "Another change to this estimate is running. Try again in a minute."
FILL_REVIEW_AGAIN = ("Not changed: the preview changed since you looked at it (another check ran, "
                     "or the estimate changed). Review the preview below and press Apply again.")
FILL_UNDO_REVIEW = ("Not undone: this page was out of date. Review it and press Undo again.")
FILL_APPLIED_DIFFERS = ("Applied, and the total, prices and quantities are unchanged, but some "
                        "line text or costs in FieldPulse are not what the app sent: {diffs} "
                        "Check the estimate, or press Undo.")
FILL_UNRESOLVED_FIRST = ("An earlier change to this estimate hasn't been checked yet. Press Check "
                         "again first.")
FILL_UNRESOLVED_NO_COPY = ("An earlier change couldn't be checked: the saved copy is missing. "
                           "Check the estimate in FieldPulse by hand.")
FILL_FIX_BY_HAND = ("Fix it by hand in FieldPulse: the lines as they were before the app "
                    "changed them are below.")
FILL_UNRESOLVED_MISMATCH = ("An earlier change to estimate {est} couldn't be confirmed. Different "
                            "from the saved copy: {diffs} ")
FILL_RECONCILED_ON_ESTIMATE = ("The earlier change is on the estimate (checked now). Undo isn't "
                               "offered for it: it wasn't checked right after it was sent.")
FILL_RECONCILED_ORIGINAL = ("The earlier change isn't on the estimate: it matches the saved "
                            "copy.")
# Round 3 rules (F-127/F-128): "applied" (= "Applied. Total checked") is set ONLY by a
# successful verify in the same job as the write. applied.after_updated_at is set ONLY from a
# read-back in the same job as one of our writes and is cleared before every PUT; Undo runs
# only while the estimate's updated_at still equals it. Check again only reads and reports.
# applied.status values no post-write check has confirmed (F-126): Apply is blocked, a new
# preview never hides them; Check again re-reads them (GET only, never a write).
# Round 4 (F-131): "edited" = a verified Apply whose estimate changed since (seen by Check
# again or a refused Undo): not unresolved (Apply allowed on a new preview), never "Applied",
# no Undo; the page shows "Fix it by hand".
# E6b (2026-11-23): the preview reads this user's line memory (jobs.get_fill_memory, best
# effort) and stores the map used in plan["memory"]; Apply rebuilds with that map, never a
# fresh read. The user's picks are remembered (jobs.remember_fill_lines) ONLY after the
# verified "applied" save in _FillCtx.apply, nowhere else.
FILL_UNRESOLVED = ("sending", "unchecked", "unclear", "differs", "restore_failed",
                   "undo_unclear")
FILL_UNRESOLVED_APPLY = ("sending", "unchecked")   # an Apply that was never read back
FILL_CHECKED = ("total", "subtotal", "status", "accepted date", "line count",
                "every price and quantity", "every group's quantity, title and visibility",
                "every item's pricebook item, title, pricing method, sku, taxable and type")
_FILL_LEASE_S = 330           # > one job's worst case (list pages + GET + PUT + GET + PUT + GET)
_FILL_LEASE_WAIT_S = 60       # a cart's jobs wait this long for each other
_FILL_LIST_PAGES = 30         # 3000 estimates; more -> refused (never a partial pick)
_FILL_LIST_BUDGET_S = 150
_FILL_HISTORY = 10
_EST_LIST_PATH = re.compile(r"/estimates\?page=[1-9][0-9]{0,2}&limit=100")
_EST_ONE_PATH = re.compile(r"/estimates/[1-9][0-9]{0,17}")


class _FillError(Exception):
    """A FieldPulse read failed; the message is shown to the user."""


def cart_fill_problem(cart):
    """Why this cart can't fill an estimate (a readable sentence), or None."""
    if not cart.get("ok"):
        return CART_NOT_READ
    parsed = cart.get("parsed") if isinstance(cart.get("parsed"), dict) else {}
    if not [it for it in parsed.get("items") or [] if isinstance(it, dict)]:
        return FILL_NO_ITEMS
    return None


def _fill_http(method, path, body, cfg):
    """The ONLY FieldPulse I/O of the cart flow: GET a page of /estimates, GET one estimate,
    PUT one estimate (send modes only). Never POST, never anything else. -> (status,
    payload). Raises _NotDelivered / _OutcomeUnknown like _send."""
    if cfg["mode"] == "off" or not cfg["base_url"] or not cfg["api_key"]:
        raise _NotDelivered("no FieldPulse write target configured")
    if method == "GET":
        if body is not None or not (_EST_LIST_PATH.fullmatch(path) or _EST_ONE_PATH.fullmatch(path)):
            raise _NotDelivered("the cart flow only reads estimates")
    elif method == "PUT":
        if (cfg["mode"] not in SEND_MODES or not _EST_ONE_PATH.fullmatch(path)
                or not isinstance(body, dict)):
            raise _NotDelivered("the cart flow only replaces one estimate, in a send mode")
    else:
        raise _NotDelivered("the cart flow only reads estimates and replaces one estimate")
    import requests  # local import: off never touches the HTTP stack
    headers = {"x-api-key": cfg["api_key"], "Accept": "application/json"}
    try:
        if method == "GET":
            resp = requests.get(cfg["base_url"] + path, headers=headers,
                                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT), allow_redirects=False)
        else:
            resp = requests.put(cfg["base_url"] + path, json=body,
                                headers={**headers, "Content-Type": "application/json"},
                                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT), allow_redirects=False)
    except requests.ConnectTimeout as exc:
        raise _NotDelivered(f"connect timeout: {type(exc).__name__}") from None
    except requests.RequestException as exc:
        raise _OutcomeUnknown(f"{type(exc).__name__}: no response") from None
    try:
        payload = resp.json()
    except ValueError:
        payload = resp.text[:_RESPONSE_CHARS]
    return resp.status_code, payload


def _fill_ok(status, payload):
    return status is not None and 200 <= status < 300 and not (
        isinstance(payload, dict) and payload.get("error") not in (None, False))


def _list_estimates(cfg):
    """Every estimate, page by page (limit 100). A repeated full page (FieldPulse ignoring
    `page`), a bad page or too many pages -> _FillError: never a partial list to pick from."""
    import time
    import estimate_fill
    deadline = time.monotonic() + _FILL_LIST_BUDGET_S
    seen = {}
    for page in range(1, _FILL_LIST_PAGES + 1):
        if time.monotonic() > deadline:
            raise _FillError("Reading the estimates from FieldPulse took too long. Press Check again.")
        try:
            status, payload = _fill_http("GET", f"/estimates?page={page}&limit=100", None, cfg)
        except (_NotDelivered, _OutcomeUnknown):
            raise _FillError("Couldn't reach FieldPulse to read the estimates. Press Check again.") from None
        items = estimate_fill.page_items(payload) if _fill_ok(status, payload) else None
        if items is None:
            raise _FillError(f"Couldn't read the estimates from FieldPulse ({_error_text(status, payload)}). "
                             "Press Check again.")
        new = 0
        for e in items:
            eid = estimate_fill._int(e.get("id"))
            if eid and eid not in seen:
                seen[eid] = e
                new += 1
        if not items or len(items) < 100:
            return list(seen.values())
        if not new:
            raise _FillError("FieldPulse's estimate list didn't page as expected, so no estimate "
                             "was picked. Press Check again.")
    raise _FillError("This account has more estimates than the app can search, so no estimate "
                     "was picked. Tell Nick.")


def _get_estimate(cfg, est_id):
    """GET one estimate -> the record dict; None when FieldPulse says 404. _FillError else."""
    import estimate_fill
    try:
        status, payload = _fill_http("GET", f"/estimates/{int(est_id)}", None, cfg)
    except (_NotDelivered, _OutcomeUnknown):
        raise _FillError("Couldn't reach FieldPulse to read the estimate. Try again.") from None
    if status == 404:
        return None
    est = estimate_fill.unwrap(payload) if _fill_ok(status, payload) else None
    if est is None:
        raise _FillError(f"Couldn't read the estimate from FieldPulse ({_error_text(status, payload)}).")
    return est


def _est_problem(est, int_cid):
    import estimate_fill
    if est is None or est.get("deleted_at") not in (None, "", False):
        return "The estimate is no longer in FieldPulse. Press Check again."
    if estimate_fill._int(est.get("customer_id")) != int_cid:
        return "That estimate isn't on this customer any more. Press Check again."
    return None


DOC_FILL_SCOPE = "vendor-documents"     # snapshot owner of document fills (a team view)
DOC_NOT_READ = "This document hasn't been read yet."
DOC_NO_CUSTOMER = "This document has no customer."
DOC_NOT_ONYX = ("Only an Onyx order preview the app could read can fill an estimate. Upload it "
                "again if it was read with problems.")


def document_fill_problem(doc):
    """O2: why this vendor document can't fill an estimate (a readable sentence), or None.
    Only a DONE Onyx order preview whose kits / add-ons were read (result.onyx + lines)."""
    if not isinstance(doc, dict) or doc.get("status") != "done":
        return DOC_NOT_READ
    r = doc.get("result") if isinstance(doc.get("result"), dict) else {}
    if not isinstance(r.get("onyx"), dict) or not r.get("lines"):
        return DOC_NOT_ONYX
    return None


class _CartSource:
    """Where a cart's fill lives and what it fills with (stage E6)."""
    noun, summary_key, memory = "cart", "cart_id", True

    def __init__(self, user_id, cart_id):
        self.scope, self.id, self.lease_key = user_id, cart_id, f"cart:{cart_id}"

    def load(self, store):
        return store.get_ferguson_cart(self.scope, self.id)

    def link_problem(self, row):
        if row.get("status") not in ("linked", "sent") or not row.get("fieldpulse_customer_id"):
            return "Link a FieldPulse customer first."
        return None

    def customer_id(self, row):
        return row.get("fieldpulse_customer_id")

    def content_problem(self, row):
        return cart_fill_problem(row)

    def products(self, row):
        import ferguson_cart
        return ferguson_cart.fill_products(row.get("parsed"))

    def save(self, store, rec, started, guard=None):
        return store.set_cart_fill(self.scope, self.id, rec, started)


class _DocumentSource:
    """Stage O2: an Onyx vendor document fills its customer's estimate with the same engine.
    A team view: its snapshots are owned by DOC_FILL_SCOPE, and it has no line memory (the
    Onyx placement is fixed: kits -> Shower Base, every add-on -> Corner Seat / Accessories)."""
    noun, summary_key, memory = "document", "document_id", False

    def __init__(self, doc_id):
        self.scope, self.id, self.lease_key = DOC_FILL_SCOPE, doc_id, f"doc:{doc_id}"

    def load(self, store):
        return store.get_vendor_document(self.id)

    def link_problem(self, row):
        if row.get("status") != "done":
            return DOC_NOT_READ
        return None if row.get("customer_id") else DOC_NO_CUSTOMER

    def customer_id(self, row):
        return row.get("customer_id")

    def content_problem(self, row):
        return document_fill_problem(row)

    def products(self, row):
        import onyx_order
        r = row.get("result") if isinstance(row.get("result"), dict) else {}
        return onyx_order.fill_products(r.get("onyx"))

    def save(self, store, rec, started, guard=None):
        return store.set_document_fill(self.id, rec, started)


CUSTOMER_NO_ONYX = ("No Onyx order preview the app could read for this customer. Upload one "
                    "first.")
FILL_SOURCE_CHANGED = ("The customer's documents or removed items changed since the preview. "
                       "Review the new preview and press Apply again.")
FILL_SOURCE_CHANGED_NOW = ("Not changed: the customer's documents or removed items changed while "
                           "applying. Press Check again and review the new preview.")
FILL_LEGACY_BLOCKS = ("Not changed: an earlier fill made from {docs} on this estimate {state}. "
                      "{action}")
CUSTOMER_ALL_REMOVED = ("Every Onyx item of this customer was removed. Put one back to fill the "
                        "estimate.")


def customer_fill_problem(documents, removed=()):
    """O3: why a customer's vendor documents can't fill an estimate, or None."""
    import onyx_order
    if not any(document_fill_problem(d) is None for d in documents or []):
        return CUSTOMER_NO_ONYX
    if not onyx_order.customer_products(documents, removed):
        return CUSTOMER_ALL_REMOVED
    return None


class _CustomerDocsSource:
    """Stage O3: the vendor documents CUSTOMER page fills the customer's estimate from ALL of
    the customer's done Onyx documents minus the removed items (record on
    vendor_customer_fills, lease "vdc:<customer_id>", snapshots owned by DOC_FILL_SCOPE, no
    line memory)."""
    noun, summary_key, memory = "customer", "customer_id", False

    def __init__(self, customer_id):
        cid = str(customer_id)
        self.scope, self.id, self.lease_key = DOC_FILL_SCOPE, cid, f"vdc:{cid}"

    # F-147: Undo and the read-only re-check of an earlier write don't need usable products.
    recovery = True

    def load(self, store):
        # F-146: the revision FIRST, then the documents: a change between the two reads makes
        # the stored revision older than the inputs, so Apply re-plans (never the reverse).
        # F-149: a failed read raises (never "nothing removed").
        fill = store.get_customer_fill(self.id) or {}
        docs = store.list_customer_vendor_documents(self.id) or []
        if not docs and not fill.get("estimate_fill"):
            return None
        customer = next((d["customer"] for d in reversed(docs)
                         if isinstance(d.get("customer"), dict)), None)
        return {"id": self.id, "customer_id": self.id, "customer": customer,
                "estimate_fill": fill.get("estimate_fill"), "documents": docs,
                "removed": list(fill.get("removed_items") or []),
                "source_rev": int(fill.get("source_rev") or 0)}

    def revision(self, row):
        return int(row.get("source_rev") or 0)

    def legacy_blockers(self, row, estimate_id=None):
        """F-148: the customer's documents whose earlier (O2) document fill is unconfirmed, or
        can still be undone on `estimate_id` -> [{document_id, filename, estimate_id, why}]."""
        out = []
        for d in row.get("documents") or []:
            rec = d.get("estimate_fill") if isinstance(d.get("estimate_fill"), dict) else {}
            a = rec.get("applied") if isinstance(rec.get("applied"), dict) else None
            if not a:
                continue
            if a.get("status") in FILL_UNRESOLVED:
                why = "unconfirmed"
            elif (a.get("status") == "applied" and a.get("after_updated_at") and a.get("snapshot_id")
                  and (estimate_id is None or int(a.get("estimate_id") or 0) == int(estimate_id))):
                why = "undoable"
            else:
                continue
            out.append({"document_id": d.get("id"), "filename": d.get("filename"),
                        "estimate_id": a.get("estimate_id"), "why": why})
        return out

    def link_problem(self, row):
        return None if row.get("documents") else "This customer has no vendor documents any more."

    def customer_id(self, row):
        return row.get("customer_id")

    def content_problem(self, row):
        return customer_fill_problem(row.get("documents"), row.get("removed"))

    def products(self, row):
        import onyx_order
        return onyx_order.customer_products(row.get("documents"), row.get("removed"))

    def save(self, store, rec, started, guard=None):
        return store.set_customer_fill(self.id, rec, started, expect_rev=guard)


def _legacy_text(blocked):
    docs = ", ".join(str(b.get("filename") or b.get("document_id")) for b in blocked[:3])
    if any(b["why"] == "unconfirmed" for b in blocked):
        # O3b: the customer page's Check again re-checks it (the document's own Check is 409).
        return FILL_LEGACY_BLOCKS.format(docs=docs, state="isn't confirmed yet",
                                         action="Press Check again on this page first.")
    return FILL_LEGACY_BLOCKS.format(docs=docs, state="can still be undone",
                                     action="Open that document and Undo it there first "
                                            "(or fix it by hand).")


def legacy_fill_problem(documents, estimate_id=None):
    """F-148: the plain reason a customer Apply is blocked by an earlier document fill, or None."""
    blocked = _CustomerDocsSource("x").legacy_blockers({"documents": documents}, estimate_id)
    return _legacy_text(blocked) if blocked else None


def fill_customer_estimate(customer_id, action, choices=None, expect=None):
    """Stage O3: plan / apply / undo for a vendor documents customer (every done Onyx document
    of the customer, removed items left out). Same engine and gate as carts / documents.
    F-148: "Check again" (plan) first re-checks, read-only, every earlier (O2) document write of
    this customer that isn't confirmed yet (the document's own record, its own lease), so an
    unconfirmed legacy write can be resolved from the customer page.
    NEVER raises; -> summary {status, message, customer_id, mode, action}."""
    if action == "plan":
        try:
            docs = _store().list_customer_vendor_documents(str(customer_id)) or []
            for b in _CustomerDocsSource(customer_id).legacy_blockers({"documents": docs}):
                if b["why"] == "unconfirmed":
                    _run_fill(_DocumentSource(b["document_id"]), "plan", None, None)
        except Exception:  # noqa: BLE001 - the customer plan below still runs (and says why)
            logger.exception("[customer %s] legacy document re-check failed", customer_id)
    return _run_fill(_CustomerDocsSource(customer_id), action, choices, expect)


def fill_cart_estimate(user_id, cart_id, action, choices=None, expect=None):
    """Plan / apply / undo the fill of one cart's estimate. NEVER raises; -> summary
    {status, message, cart_id, mode, action}. `expect` (apply / undo) = what the user saw
    when pressing the button: apply {preview_id, estimate_id}, undo {estimate_id,
    snapshot_id}; anything else (incl. None: a job queued before F-124) -> nothing written."""
    return _run_fill(_CartSource(user_id, cart_id), action, choices, expect)


def fill_document_estimate(doc_id, action, choices=None, expect=None):
    """Stage O2: the same plan / apply / undo for an Onyx vendor document (record on
    vendor_documents.estimate_fill, lease "doc:<id>", same write-mode gate as carts:
    FIELDPULSE_CART_WRITE_MODE, else FIELDPULSE_WRITE_MODE). NEVER raises; -> summary
    {status, message, document_id, mode, action}."""
    return _run_fill(_DocumentSource(doc_id), action, choices, expect)


def _run_fill(src, action, choices, expect):
    started = datetime.now(timezone.utc).isoformat()
    try:
        out = _fill_source(src, action, choices, started, expect)
    except Exception as exc:  # noqa: BLE001 — never fails the worker job loudly
        logger.exception("[%s] %s estimate fill crashed", src.id, src.noun)
        report(exc, f"{src.noun.capitalize()} estimate fill crashed", job_id=src.id,
               action=str(action)[:10])
        out = {"status": "attention", src.summary_key: src.id, "mode": None,
               "message": "The estimate fill hit an internal error. Nothing more was changed."}
        try:
            row = src.load(_store())
            if row is not None:
                rec = dict(row.get("estimate_fill") or {})
                rec.update(state="attention", message=out["message"], error=out["message"],
                           at=datetime.now(timezone.utc).isoformat(), pending=None,
                           preview_id=None)
                src.save(_store(), rec, started)
        except Exception:  # noqa: BLE001
            logger.exception("[%s] could not record the fill crash", src.id)
    out.setdefault("action", action)
    return out


def _fill(user_id, cart_id, action, choices, started, expect=None):
    """The cart path without the crash handler (tests use it to simulate a worker death)."""
    return _fill_source(_CartSource(user_id, cart_id), action, choices, started, expect)


def _fill_source(src, action, choices, started, expect=None):
    import time
    import uuid
    import estimate_fill
    cfg = _config(cart=True)       # carts AND documents: "estimate fills" share this gate
    mode = cfg["mode"]
    store = _store()
    gone = f"The {src.noun} no longer exists."
    base = {src.summary_key: src.id, "mode": mode, "action": action}
    if action not in FILL_ACTIONS:
        return {**base, "status": "skipped", "message": "Unknown action."}
    if src.load(store) is None:
        return {**base, "status": "skipped", "message": gone}
    holder = uuid.uuid4().hex
    deadline = time.monotonic() + _FILL_LEASE_WAIT_S
    while not store.claim_fill_lease(src.lease_key, holder, _FILL_LEASE_S):
        if time.monotonic() > deadline:
            logger.warning("[%s] fill %s: another job for this %s is still running", src.id,
                           action, src.noun)
            return {**base, "status": "busy", "message": FILL_BUSY}
        time.sleep(2)
    try:
        row = src.load(store)       # fresh, under the lease
        if row is None:
            return {**base, "status": "skipped", "message": gone}
        ctx = _FillCtx(store, cfg, src, row, action, started)
        return ctx.run(choices, estimate_fill, expect)
    finally:
        store.release_fill_lease(src.lease_key, holder)


def _edited_msg(with_what, plain, changes):
    """R6: the "edited" message, naming what changed when it is known."""
    import estimate_fill
    return with_what.format(what=estimate_fill.changes_text(changes)) if changes else plain


def _diff_text(diffs, n=3):
    shown = " ".join(str(d) for d in (diffs or [])[:n])
    more = len(diffs or []) - n
    return shown + (f" (+{more} more)" if more > 0 else "")


def _n(count, one, many):
    return f"{count} {one if count == 1 else many}"


def _preview_message(plan):
    """E6b: plain words for a preview. Only products with suggested lines the app couldn't
    choose between count as "must decide"; products with no suggested line are skipped unless
    picked; say so when Apply works with no picks at all."""
    fill = plan.get("change_count") or 0
    amb = [a for a in plan.get("ambiguous") or [] if isinstance(a, dict)]
    decide = sum(1 for a in amb if a.get("candidates"))
    none = len(amb) - decide
    parts = [_n(fill, "line to fill", "lines to fill")]
    if decide:
        parts.append(_n(decide, "product needs", "products need") + " you to pick "
                     + ("its line (skipped if you don't)" if decide == 1
                        else "their line (skipped if you don't)"))
    if none:
        parts.append(_n(none, "product has", "products have")
                     + " no suggested line and will be skipped unless you pick one")
    text = "Preview ready: " + "; ".join(parts) + "."
    if fill and not decide:
        text += " Apply works without any picks."
    return text + " Nothing is changed until you press Apply."


class _FillCtx:
    """One fill job for one cart or document (holds the record being written). `src` says
    where the record lives (_CartSource / _DocumentSource); everything else is shared."""

    def __init__(self, store, cfg, src, row, action, started):
        self.store, self.cfg, self.src, self.row = store, cfg, src, row
        # user_id = the snapshot / memory owner (the cart's user; DOC_FILL_SCOPE for documents)
        self.user_id, self.cart_id = src.scope, src.id
        self.action, self.started = action, started
        self.rec = dict(row.get("estimate_fill") or {})
        self.mode = cfg["mode"]

    def save(self, state, message, error=None, **fields):
        """Write the record (kept fields + `fields`) and one history entry -> summary."""
        now = datetime.now(timezone.utc).isoformat()
        rec = {k: self.rec.get(k) for k in ("estimate", "candidates", "chosen_estimate_id",
                                            "plan", "fingerprint", "preview_id", "choices",
                                            "applied", "last")}
        if "plan" in fields and "choices" not in fields:
            rec["choices"] = None       # F-130: the line picks belong to the plan they built
        rec.update(fields)
        last = rec.get("last") if isinstance(rec.get("last"), dict) else {}
        entry = {"at": now, "action": self.action, "state": state, "mode": self.mode,
                 "estimate_id": (rec.get("estimate") or {}).get("id"),
                 "message": (error or message or "")[:300],
                 "http_status": last.get("http_status") if fields.get("last") else None}
        history = [entry] + [h for h in (self.rec.get("history") or []) if isinstance(h, dict)]
        rec.update(state=state, message=message, error=error, mode=self.mode, at=now,
                   pending=fields.get("pending"), history=history[:_FILL_HISTORY])
        # False = the cart / document is gone (deleted meanwhile): callers about to write
        # check `saved`.
        guard = getattr(self, "_save_guard", None)
        self.saved = bool(self.src.save(self.store, rec, self.started, guard))
        if guard is not None and not self.saved:
            return None             # F-146: the guarded pre-PUT save lost: the record is unchanged
        self.rec = rec
        logger.info("[%s] estimate fill %s: %s (%s)", self.cart_id, self.action, state, self.mode)
        return {"status": state, "message": error or message, self.src.summary_key: self.cart_id,
                "mode": self.mode, "action": self.action,
                "estimate_id": (rec.get("estimate") or {}).get("id")}

    def _gone(self):
        logger.warning("[%s] fill %s: the %s was deleted; nothing sent", self.cart_id,
                       self.action, self.src.noun)
        return {"status": "skipped",
                "message": f"The {self.src.noun} no longer exists. Nothing was changed.",
                self.src.summary_key: self.cart_id, "mode": self.mode, "action": self.action}

    def refuse(self, message, state="refused"):
        return self.save(state, message, error=message)

    def run(self, choices, ef, expect=None):
        self.ef = ef
        if self.mode == "off":
            return self.save("off", "FieldPulse sync is off. Nothing was read or changed.")
        row, src = self.row, self.src
        # F-147 (customer source only): Undo and the re-check of an earlier write work without
        # usable products; only a NEW preview / Apply needs them (self.content_note).
        recovery = getattr(src, "recovery", False) and (
            self.action == "undo" or (self.action == "plan" and self._applied() is not None))
        self.content_note = None
        problem = src.link_problem(row)
        if problem and not recovery:
            return self.refuse(problem)
        self.int_cid = _int_id(src.customer_id(row))
        if self.int_cid is None:
            return self.refuse(f"{VENDOR_NOT_LINKED}.")
        problem = problem or src.content_problem(row)
        if problem:
            if not recovery:
                return self.refuse(problem)
            self.content_note = problem
        if not self.cfg["base_url"] or not self.cfg["api_key"]:
            return self.refuse("Can't reach FieldPulse: FIELDPULSE_WRITE_BASE_URL / "
                               "FIELDPULSE_WRITE_API_KEY are not set.", "needs_config")
        self.products = [] if self.content_note else src.products(row)
        try:
            if self.action == "plan":
                return self.plan()
            if self.action == "apply":
                return self.with_estimate_lease(lambda: self.apply(choices, expect))
            return self.with_estimate_lease(lambda: self.undo(expect))
        except _FillError as exc:
            return self.refuse(str(exc), "attention")

    def with_estimate_lease(self, fn):
        import uuid
        est_id = (self.rec.get("applied") or {}).get("estimate_id") if self.action == "undo" \
            else (self.rec.get("estimate") or {}).get("id")
        if not est_id:
            return self.refuse("Nothing to undo." if self.action == "undo"
                               else "Check the estimate first.")
        self.est_id = int(est_id)
        key, holder = f"est:{self.est_id}", uuid.uuid4().hex
        if not self.store.claim_fill_lease(key, holder, _FILL_LEASE_S):
            return self.refuse(FILL_BUSY, "attention")
        try:
            return fn()
        finally:
            self.store.release_fill_lease(key, holder)

    def _applied(self):
        a = self.rec.get("applied")
        return a if isinstance(a, dict) else None

    def _unresolved(self):
        """The saved write record that no real check has confirmed yet (F-126), or None."""
        a = self._applied()
        return a if a and a.get("status") in FILL_UNRESOLVED else None

    def _snapshot(self, applied):
        """The saved copy behind `applied` -> (estimate dict, its customer id) or (None, None)
        when it is missing / not this estimate / not the customer the write was for."""
        ef = self.ef
        sid = applied.get("snapshot_id")
        snap = self.store.get_estimate_snapshot(self.user_id, sid) if sid else None
        est = snap.get("estimate") if isinstance(snap, dict) else None
        if not isinstance(est, dict) or int(snap.get("estimate_id") or 0) != \
                int(applied.get("estimate_id") or 0):
            return None, None
        cid = ef._int(est.get("customer_id"))
        if cid is None or (applied.get("customer_id") is not None
                           and ef._int(applied.get("customer_id")) != cid):
            return None, None
        return est, cid

    # --- plan -------------------------------------------------------------------------------

    def _preview(self, est, message, candidates=None, note=None, **extra):
        import uuid
        ef = self.ef
        plan = ef.build_plan(est, self.products, remembered=self._memory())
        fields = {"estimate": ef.summary(est), "plan": plan, "fingerprint": ef.fingerprint(est),
                  "preview_id": uuid.uuid4().hex, **extra}
        if candidates is not None:
            fields["candidates"] = candidates
        if message is None:
            if plan["change_count"] or plan["ambiguous"]:
                message = _preview_message(plan)
            elif plan["matched"]:
                message = "Nothing to change: the matching lines are already filled in."
            else:
                message = f"Nothing on this estimate matches the {self.src.noun}'s products."
        if note:
            message = f"{note} {message}"
        if "commission_recipient_id" in est and est.get("commission_recipient_id") in (None, "", 0):
            fields["notice"] = FILL_COMMISSION_NOTE      # O3: shown on the card before Apply
        rev = getattr(self.src, "revision", None)
        if rev is not None:
            fields["source_rev"] = rev(self.row)         # F-146: the inputs this preview shows
        if getattr(self, "content_note", None):
            # F-147: a recovery re-check without usable products: nothing can be applied.
            fields["preview_id"] = None
            message = f"{message} {self.content_note}" if message else self.content_note
        return self.save("preview", message, **fields)

    def _kept_by_fieldpulse(self, saved, after, side_values):
        """O3 / F-145: the top-level fields FieldPulse set by itself on the Apply being undone
        that it still has, when (1) their current value is EXACTLY the value recorded on that
        Apply (`side_values` {field: value}, typed comparison) and (2) they are the ONLY
        difference left from the saved copy; else None (a real difference: Needs attention).
        A record without recorded values (before F-145) excuses nothing."""
        ef = self.ef
        if not isinstance(side_values, dict) or not isinstance(saved, dict) \
                or not isinstance(after, dict):
            return None
        fields = [k for k in side_values if k in ef.TOP_KEYS and k != "line_items"]
        if not fields:
            return None
        try:
            put_after = ef.build_put_body(after)
            if any(not ef.bodies_match(put_after.get(k), side_values.get(k), k) for k in fields):
                return None             # FieldPulse holds ANOTHER value now: not excused
            patched = {**saved, **{k: after.get(k) for k in fields}}
            if ef.restore_diffs(patched, after):
                return None             # anything else different: not excused
            put_saved = ef.build_put_body(saved)
        except ValueError:
            return None
        kept = [k for k in fields if not ef.bodies_match(put_saved.get(k), put_after.get(k), k)]
        return kept or None

    def _excused(self, applied, saved, current):
        """O3b: the fields FieldPulse set by itself that are the ONLY difference between the
        saved copy and the estimate now, or None. A record WITH side_values: the strict F-145
        rule (exactly the recorded value). A record WITHOUT them (before F-145): only the
        verified case, commission_recipient_id named in side_changes, empty in the saved copy,
        set now, and nothing else different (docs/FIELDPULSE_API.md, VERIFIED 2026-11-29: a PUT
        fills an empty recipient with the author and can't clear it)."""
        if isinstance(applied.get("side_values"), dict):
            return self._kept_by_fieldpulse(saved, current, applied.get("side_values"))
        ef = self.ef
        field = "commission_recipient_id"
        if field not in (applied.get("side_changes") or []):
            return None
        if not isinstance(saved, dict) or not isinstance(current, dict):
            return None
        if saved.get(field) not in (None, "", 0) or current.get(field) in (None, "", 0):
            return None
        try:
            if ef.restore_diffs({**saved, field: current.get(field)}, current):
                return None             # anything else different: not excused
        except ValueError:
            return None
        return [field]

    @staticmethod
    def _field_words(fields):
        return " and ".join(_FIELD_WORDS.get(k, k.replace("_", " ")) for k in fields)

    def _memory(self):
        """E6b: this user's remembered lines for the cart's products ({memory_key: item_id}).
        Best effort: a read failure means no memory (the plan falls back to the type)."""
        if not self.src.memory:
            return {}           # O2: documents have no line memory (fixed Onyx placement)
        keys = sorted({k for k in (self.ef.memory_key(p.get("brand"), p.get("model"))
                                   for p in self.products or []) if k})
        if not keys:
            return {}
        try:
            return self.store.get_fill_memory(self.user_id, keys) or {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] line memory unavailable (%s)", self.cart_id, type(exc).__name__)
            return {}

    def _remember(self, plan):
        """E6b: after a VERIFIED Apply only (never dry run / refused / unverified): store the
        user's picks (brand+model -> item id). Best effort, never changes the result."""
        pairs = self.ef.picks_to_remember(plan) if self.src.memory else None
        if not pairs:
            return
        try:
            self.store.remember_fill_lines(self.user_id, pairs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] could not store line memory (%s)", self.cart_id,
                           type(exc).__name__)

    def _reconcile(self, applied):
        """F-126/F-128: an earlier write that was never confirmed, READ now (GET only, never a
        write, never an Undo authorisation, never "applied"). -> (record to keep, note) when
        the estimate is exactly the saved copy (the write isn't on it) or exactly what an
        Apply that was never read back sent; else (None, None, saved attention summary)."""
        ef = self.ef
        est_id = int(applied.get("estimate_id") or 0)
        snap, _cid = self._snapshot(applied)
        if snap is None:
            msg = f"{FILL_UNRESOLVED_NO_COPY}"
            return None, None, self.save("attention", msg, error=msg, preview_id=None)
        current = _get_estimate(self.cfg, est_id)
        if current is None or current.get("deleted_at") not in (None, "", False):
            msg = "The estimate the app changed earlier is no longer in FieldPulse. Check it by hand."
            return None, None, self.save("attention", msg, error=msg, preview_id=None)
        try:
            left = ef.restore_diffs(snap, current)
        except ValueError:
            left = ["The saved copy couldn't be compared."]
        if not left:
            # Exactly the saved copy: the earlier change isn't on it (never landed / undone).
            return ({**applied, "status": "not_on_estimate", "after_updated_at": None,
                     "checked_at": _now_iso()}, FILL_RECONCILED_ORIGINAL, None)
        kept = self._excused(applied, snap, current)
        if kept:
            # O3b: the saved copy except a field FieldPulse set itself and won't clear.
            words = self._field_words(kept)
            if applied.get("status") == "undo_unclear":
                return ({**applied, "status": "undone", "after_updated_at": None,
                         "kept_by_fieldpulse": kept, "checked_at": _now_iso()},
                        FILL_UNDONE_KEPT.format(what=words), None)
            return ({**applied, "status": "not_on_estimate", "after_updated_at": None,
                     "kept_by_fieldpulse": kept, "checked_at": _now_iso()},
                    FILL_RECONCILED_ORIGINAL + FILL_RESTORED_KEPT.format(what=words), None)
        last = self.rec.get("last") if isinstance(self.rec.get("last"), dict) else {}
        req = last.get("request") if isinstance(last.get("request"), dict) else {}
        apply_body = (req.get("body") if req.get("at") == applied.get("at") and not req.get("undo")
                      and req.get("path") == f"/estimates/{est_id}" else None)
        if (applied.get("status") in FILL_UNRESOLVED_APPLY and applied.get("op") != "undo"
                and isinstance(apply_body, dict)):
            try:
                same = ef.bodies_match(ef.build_put_body(current), apply_body)
            except ValueError:
                same = False
            if same and not ef.verify_write(snap, apply_body, current):
                # On the estimate as sent, but checked only now: NOT "applied", no Undo.
                return ({**applied, "status": "checked_later", "after_updated_at": None,
                         "checked_at": _now_iso()}, FILL_RECONCILED_ON_ESTIMATE, None)
        kept = {**applied, "reconcile": {"at": _now_iso(), "diffs": left[:20]}}
        after = applied.get("after_updated_at")
        if after and ef.fingerprint(current) == after:
            tail = "Press Undo to put the saved copy back, or fix it by hand in FieldPulse."
        else:
            if after:       # edited since the app's own read-back: Undo is never safe again
                kept.update(after_updated_at=None, edited_since=_now_iso())
            tail = FILL_FIX_BY_HAND
        msg = FILL_UNRESOLVED_MISMATCH.format(est=est_id, diffs=_diff_text(left)) + tail
        return None, None, self.save("attention", msg, error=msg, applied=kept, preview_id=None)

    def _edited(self, a, current):
        """R6: was the estimate of write record `a` edited since the app's own read-back?
        `current` = a GET (None = 404). -> None (not edited) or a list of what changed in
        plain words ([] = edited, what isn't known). A VERIFIED Apply that stored its content
        (`written`, from the same-job read-back) compares CONTENT (estimate_fill.
        content_changes: updated_at and fields outside the PUT body ignored, so the QuickBooks
        sync's updated_at bump is not an edit). Everything else (records from before R6, any
        other status) keeps the rule "updated_at is no longer the read-back's"."""
        ef = self.ef
        if current is None or current.get("deleted_at") not in (None, "", False):
            return ["the estimate was deleted"]
        written = a.get("written") if a.get("status") == "applied" else None
        if isinstance(written, dict):
            try:
                return ef.content_changes(written, current) or None
            except ValueError:
                pass
        return None if ef.fingerprint(current) == a.get("after_updated_at") else []

    def _note_read(self, est_id, current):
        """F-131 (R5, R6): the ONE rule for every read of an estimate during Check again. When
        `est_id` is the estimate of a verified Apply (status "applied" + after_updated_at)
        and `current` (the GET result, None = 404) is gone or was edited since (_edited: its
        content, or for an old record its updated_at), the "edited" state is SAVED right away
        (one conditional write, the request stays pending), before any further GET / plan /
        lookup, so no later failure or read can bring back Applied / Total checked / Undo.
        -> note (names what changed) or None."""
        a = self._applied()
        if (not a or a.get("status") != "applied" or not a.get("after_updated_at")
                or int(a.get("estimate_id") or 0) != int(est_id or 0)):
            return None
        changes = self._edited(a, current)
        if changes is None:
            return None
        msg = _edited_msg(FILL_EDITED_SINCE_WHAT, FILL_EDITED_SINCE, changes)
        self.save("attention", msg, preview_id=None,
                  applied={**a, "status": "edited", "after_updated_at": None,
                           "edited_since": _now_iso(), "edited_changes": changes[:20]},
                  pending=self.rec.get("pending"))
        return msg

    def _check_applied(self):
        """F-131: Check again re-reads the estimate of a verified Apply (the one Undo is
        offered for, even after a relink) first; see _note_read. -> note or None."""
        a = self._applied()
        if not a or a.get("status") != "applied" or not a.get("after_updated_at"):
            return None
        est_id = int(a.get("estimate_id") or 0)
        return self._note_read(est_id, _get_estimate(self.cfg, est_id))

    def plan(self, note=None):
        ef = self.ef
        unresolved = self._unresolved()
        keep = {}
        edited = self._check_applied()
        if edited:
            note = " ".join(n for n in (note, edited) if n)
        if unresolved:
            applied, rnote, attention = self._reconcile(unresolved)
            if attention is not None:
                return attention
            if applied.get("status") == "checked_later":
                keep = {"applied": applied}
            else:
                keep = {"applied": None, "undone": applied}
            note = " ".join(n for n in (note, rnote) if n) or None
        estimates = _list_estimates(self.cfg)
        pick = ef.pick_target(estimates, self.int_cid, self.rec.get("chosen_estimate_id"))
        pre = f"{note} " if note else ""
        if pick["state"] == "none":
            return self.save("no_estimate", pre + FILL_NO_ESTIMATE, estimate=None, candidates=[],
                             plan=None, fingerprint=None, preview_id=None, **keep)
        if pick["state"] == "choose":
            return self.save("needs_estimate", pre + FILL_CHOOSE, estimate=None,
                             candidates=pick["candidates"], plan=None, fingerprint=None,
                             preview_id=None, **keep)
        est = _get_estimate(self.cfg, pick["target_id"])
        # The same rule for this read: it may be the applied estimate, edited since the first GET.
        seen = None if edited else self._note_read(pick["target_id"], est)
        if seen:
            note = " ".join(n for n in (note, seen) if n)
            pre = f"{note} "
        problem = _est_problem(est, self.int_cid)
        if problem:
            return self.save("attention", pre + problem, error=problem, preview_id=None, **keep)
        return self._preview(est, None, candidates=pick["candidates"], note=note, **keep)

    # --- apply ------------------------------------------------------------------------------

    def _put(self, body):
        """-> (status|None, payload, err|None, delivered: bool)."""
        req = {"method": "PUT", "path": f"/estimates/{self.est_id}", "body": body}
        try:
            status, payload = _fill_http("PUT", req["path"], body, self.cfg)
        except _NotDelivered as exc:
            report(message="FieldPulse estimate fill not delivered", level="warning",
                   step="cart_fill", mode=self.mode)
            return None, None, str(exc), False
        except _OutcomeUnknown:
            report(message="FieldPulse estimate fill, outcome unknown", level="warning",
                   step="cart_fill", mode=self.mode)
            return None, None, "no answer", True
        logger.info("[%s] FieldPulse estimate %s PUT -> HTTP %s", self.cart_id, self.est_id, status)
        if _fill_ok(status, payload):
            return status, payload, None, True
        report(message=f"FieldPulse estimate fill failed (HTTP {status})", level="warning",
               step="cart_fill", http_status=status, mode=self.mode)
        return status, payload, _error_text(status, payload), True

    def _read_back(self):
        try:
            return _get_estimate(self.cfg, self.est_id)
        except _FillError:
            return None

    def apply(self, choices, expect=None):
        ef = self.ef
        plan = self.rec.get("plan")
        if not isinstance(plan, dict) or self.rec.get("fingerprint") is None:
            return self.refuse("Check the estimate first.")
        if self._unresolved():
            return self.refuse(FILL_UNRESOLVED_FIRST, "attention")
        # F-124: only the preview the user approved, on the estimate they saw.
        exp = expect if isinstance(expect, dict) else {}
        if (not self.rec.get("preview_id") or exp.get("preview_id") != self.rec.get("preview_id")
                or ef._int(exp.get("estimate_id")) != self.est_id):
            return self.refuse(FILL_REVIEW_AGAIN)
        allowed, why = _send_gate(self.cfg, self.int_cid)
        if self.mode != "dry_run" and not allowed:
            return self.refuse(f"Not changed: {_not_sent_reason(self.cfg, why)}.")
        fresh = _get_estimate(self.cfg, self.est_id)
        problem = _est_problem(fresh, self.int_cid)
        if problem:
            return self.refuse(problem, "attention")
        if ef.fingerprint(fresh) != self.rec.get("fingerprint"):
            return self._preview(fresh, FILL_STALE)          # re-plan, NO write
        rev = getattr(self.src, "revision", None)
        if rev is not None and rev(self.row) != self.rec.get("source_rev"):
            # F-146: a document / removal changed since the preview (row loaded under the
            # customer lease): re-plan from the current inputs, NO write.
            return self._preview(fresh, FILL_SOURCE_CHANGED)
        blockers = getattr(self.src, "legacy_blockers", None)
        blocked = blockers(self.row, self.est_id) if blockers else []
        if blocked:
            return self.refuse(_legacy_text(blocked), "attention")
        # F-130: once an Apply turned picks into a plan (shown with them resolved), a retry of
        # the SAME preview keeps those stored picks; picks sent with this request replace the
        # stored one for the same product (the route accepts only products still shown as
        # "Which line?", so they never clash with a resolved one). No picks sent = stored only.
        stored = self.rec.get("choices") if isinstance(self.rec.get("choices"), dict) else {}
        use = {**stored, **(choices if isinstance(choices, dict) else {})}
        try:
            # The memory the user's preview was built with (not a fresh read: the plan must
            # be exactly the one they saw).
            plan2 = ef.build_plan(fresh, self.products, use, remembered=plan.get("memory"))
            body = ef.build_put_body(fresh, plan2)
        except ValueError as exc:
            return self.refuse(f"Not changed: {exc}")
        if not plan2["change_count"]:
            return self.save("preview", "Nothing to change: no line would be different.",
                             plan=plan2, choices=use)
        now = datetime.now(timezone.utc).isoformat()
        request = {"method": "PUT", "path": f"/estimates/{self.est_id}", "body": body,
                   "mode": self.mode, "at": now}
        if self.mode == "dry_run":
            return self.save("dry_run", FILL_DRY_RUN, plan=plan2, choices=use,
                             last={"request": request, "response": None, "http_status": None})
        snapshot_id = self.store.save_estimate_snapshot(self.user_id, self.cart_id, self.est_id,
                                                        fresh, "before_apply")
        customer = self.row.get("customer") if isinstance(self.row.get("customer"), dict) else {}
        applied = {"estimate_id": self.est_id, "snapshot_id": snapshot_id, "at": now,
                   "before_updated_at": ef.fingerprint(fresh), "after_updated_at": None,
                   "mode": self.mode, "customer_id": self.int_cid,
                   "customer_name": customer.get("display_name"),
                   "estimate": ef.summary(fresh), "op": "apply",
                   # What these lines were before (shown with "Fix it by hand").
                   "saved_lines": [{"line_title": m.get("line_title"), "title": m.get("title"),
                                    "description": m.get("old_description"),
                                    "unit_cost": m.get("old_unit_cost")}
                                   for m in plan2["matched"] if m.get("changes")]}
        prior_applied = self.rec.get("applied")
        prior_preview = self.rec.get("preview_id")     # still valid while nothing changed
        # Recorded BEFORE the PUT: a worker that dies mid-request leaves "applying" + the
        # snapshot id behind (the page then says to check the estimate; Check again verifies).
        self._save_guard = self.rec.get("source_rev") if rev is not None else None
        try:
            self.save("applying", "Changing the estimate in FieldPulse…", plan=plan2, choices=use,
                      preview_id=None, applied={**applied, "status": "sending"},
                      last={"request": request, "response": None, "http_status": None})
        finally:
            self._save_guard = None
        if not self.saved and rev is not None:
            # F-146: a remove / put back / delete / new read committed first: NO write.
            return self.refuse(FILL_SOURCE_CHANGED_NOW, "attention")
        if not self.saved:          # F-132: no durable record of this write -> never send it
            return self._gone()
        status, payload, err, delivered = self._put(body)
        response = _clip_response(status, payload) if status is not None else None
        last = {"request": request, "response": response, "http_status": status}
        if not delivered:
            return self.save("failed", f"Not changed: couldn't reach FieldPulse ({err}). "
                             "Press Apply again.", error="Not changed: couldn't reach FieldPulse.",
                             applied=prior_applied, last=last, preview_id=prior_preview)
        after = self._read_back()
        if after is None:
            msg = FILL_NOT_CHECKED
            return self.save("attention", msg, error=msg, last=last,
                             applied={**applied, "status": "unchecked"})
        protected = ef.check_unchanged(fresh, after)
        if protected:
            return self._restore(fresh, applied, last, protected, after, body)
        if err:
            if ef.fingerprint(after) != ef.fingerprint(fresh):
                msg = (f"FieldPulse answered with an error ({err}), but the estimate changed. "
                       "Check it in FieldPulse, or press Undo.")
                sv = self._side_values(after, body)      # F-152: keep the evidence
                return self.save("attention", msg, error=msg, last=last,
                                 applied={**applied, "status": "unclear", "side_values": sv,
                                          "side_changes": sorted(sv),
                                          "after_updated_at": ef.fingerprint(after)})
            msg = f"Not changed: FieldPulse refused the change ({err})."
            return self.save("failed", msg, error=msg, last=last, applied=prior_applied,
                             preview_id=prior_preview)
        try:
            back = ef.build_put_body(after)
        except ValueError:
            back = {}
        # Fields outside the lines that FieldPulse changed by itself (the docs' write test saw
        # commission_recipient_id set by a PUT): named, never silently accepted.
        side = sorted(k for k in body if k != "line_items"
                      and not ef.bodies_match(back.get(k), body.get(k), k))
        diffs = ef.verify_write(fresh, body, after)     # line text + my price as sent
        # F-145: the exact values FieldPulse set by itself on this Apply (Undo / restore may
        # excuse only these values on these fields).
        side_values = {k: back.get(k) for k in side}
        rec_applied = {**applied, "after_updated_at": ef.fingerprint(after),
                       "side_values": side_values,
                       "checked": list(FILL_CHECKED), "as_planned": not diffs,
                       "side_changes": side}
        fields = {"last": {**last, "diffs": diffs} if diffs else last,
                  "estimate": ef.summary(after), "fingerprint": ef.fingerprint(after)}
        if diffs:
            msg = FILL_APPLIED_DIFFERS.format(diffs=_diff_text(diffs))
            return self.save("attention", msg, error=msg,
                             applied={**rec_applied, "status": "differs"}, **fields)
        message = FILL_APPLIED
        if side:
            message += f" FieldPulse also changed: {', '.join(side)}. Check the estimate."
        # R6: the content this verified Apply left on the estimate (Undo / Check again compare
        # it, not updated_at); None = can't be built -> the updated_at rule stays.
        out = self.save("applied", message, applied={**rec_applied, "status": "applied",
                                                     "written": ef.written_content(after)},
                        **fields)
        self._remember(plan2)           # verified by verify_write in this job: only here
        return out

    def _side_values(self, apply_after, apply_body):
        """F-152: {field: value} FieldPulse set by itself on THIS Apply (its read-back vs the
        PUT body; top-level fields only). Evidence kept on every record of that write until it
        is resolved, never taken from a restore / Undo answer."""
        ef = self.ef
        if not isinstance(apply_after, dict) or not isinstance(apply_body, dict):
            return {}
        try:
            back = ef.build_put_body(apply_after)
        except ValueError:
            return {}
        return {k: back.get(k) for k in apply_body if k != "line_items"
                and not ef.bodies_match(back.get(k), apply_body.get(k), k)}

    def _restore(self, fresh, applied, last, diffs, apply_after=None, apply_body=None):
        """Our PUT changed something that must never change: PUT the snapshot back, then the
        same strict check as Undo (everything equal to the saved copy)."""
        ef = self.ef
        # F-152: the Apply's own side evidence, BEFORE the restore (kept on restored /
        # restore_failed so a later Undo can excuse exactly these values).
        side_values = self._side_values(apply_after, apply_body)
        applied = {**applied, "side_values": side_values, "side_changes": sorted(side_values)}
        logger.error("[%s] estimate %s changed after the fill (%d difference(s)): restoring",
                     self.cart_id, self.est_id, len(diffs))
        report(message="FieldPulse estimate changed after the fill; restoring", level="error",
               step="cart_fill", mode=self.mode)
        restore_body = ef.build_put_body(fresh)
        # Still "sending" (saved before the Apply PUT): a crash from here on leaves no Undo.
        status, payload, err, _delivered = self._put(restore_body)
        after = self._read_back()
        # F-125: restored = EVERY field of the saved copy, not only the checked ones.
        left = (ef.restore_diffs(fresh, after) if after is not None
                else ["The estimate couldn't be read back."])
        last = {**last, "diffs": diffs, "restore_diffs": left,
                "restore_request": {"method": "PUT", "path": f"/estimates/{self.est_id}",
                                    "body": restore_body},
                "restore_response": _clip_response(status, payload) if status is not None else None}
        total_moved = any(d.startswith(("Total", "Subtotal")) for d in diffs)
        kept = None
        if left and after is not None and side_values:
            # O3: fields FieldPulse set by itself on that Apply PUT and keeps after the restore.
            kept = self._kept_by_fieldpulse(fresh, after, side_values)
            if kept:
                left = []
                last = {**last, "restore_diffs": [], "kept_by_fieldpulse": kept}
        if not left:
            msg = FILL_RESTORED if total_moved else FILL_RESTORED_OTHER
            if kept:
                msg += FILL_RESTORED_KEPT.format(what=self._field_words(kept))
            return self.save("attention", msg, error=msg, last=last, preview_id=None,
                             applied={**applied, "status": "restored", "after_updated_at": None},
                             estimate=ef.summary(after), fingerprint=None, plan=None)
        msg = f"{FILL_NOT_RESTORED} {FILL_FIX_BY_HAND}" if after is None else \
            f"{FILL_NOT_RESTORED} Still different: {_diff_text(left)} Press Undo, or fix it by hand."
        return self.save("attention", msg, error=msg, last=last, preview_id=None,
                         applied={**applied, "status": "restore_failed",
                                  "after_updated_at": ef.fingerprint(after) if after else None})

    # --- undo -------------------------------------------------------------------------------

    def undo(self, expect=None):
        ef = self.ef
        applied = self._applied() or {}
        state = self.rec.get("state") or "applied"
        if not applied.get("snapshot_id") or not applied.get("after_updated_at"):
            return self.refuse("Nothing to undo.", state)
        exp = expect if isinstance(expect, dict) else {}
        if ef._int(exp.get("estimate_id")) != self.est_id or \
                ef._int(exp.get("snapshot_id")) != ef._int(applied.get("snapshot_id")):
            msg = FILL_UNDO_REVIEW
            return self.save(state, msg, error=msg)
        # F-123: everything about this undo comes from the write it undoes (the saved copy
        # and the customer it was written for), never from the cart's / document's current link.
        snap, target_cid = self._snapshot(applied)
        if snap is None:
            return self.refuse("The saved copy of the estimate is missing; undo by hand.",
                               "attention")
        allowed, why = _send_gate(self.cfg, target_cid)
        if not allowed:
            msg = f"Not undone: {_not_sent_reason(self.cfg, why)}."
            return self.save(state, msg, error=msg)
        current = _get_estimate(self.cfg, self.est_id)
        gone = current is None or current.get("deleted_at") not in (None, "", False)
        if not gone and ef._int(current.get("customer_id")) != target_cid:
            msg = "That estimate isn't on the customer it was filled for any more; undo by hand."
            return self.save(state, msg, error=msg)
        changes = self._edited(applied, current)    # gone -> ["the estimate was deleted"]
        if changes is not None:
            # F-128 / R6: edited since the app's own read-back (content changed; for an old
            # record or an unconfirmed write: updated_at moved) -> Undo is never safe again.
            # F-137: a deleted estimate too, saved the same way (no PUT, Undo never offered again).
            msg = FILL_UNDO_GONE if gone else \
                _edited_msg(FILL_UNDO_EDITED_WHAT, FILL_UNDO_EDITED, changes)
            return self.save("attention", msg, error=msg,
                             applied={**applied, "after_updated_at": None,
                                      "status": "edited" if applied.get("status") == "applied"
                                      else applied.get("status"),
                                      "edited_since": _now_iso(),
                                      "edited_changes": changes[:20]})
        try:
            body = ef.build_put_body(snap)
        except ValueError as exc:
            return self.refuse(f"Not undone: {exc}", "attention")
        self.store.save_estimate_snapshot(self.user_id, self.cart_id, self.est_id, current,
                                          "before_undo")
        request = {"method": "PUT", "path": f"/estimates/{self.est_id}", "body": body,
                   "mode": self.mode, "at": datetime.now(timezone.utc).isoformat(), "undo": True}
        prior_preview = self.rec.get("preview_id")
        # F-127: recorded BEFORE the PUT. A job that dies from here on leaves "sending" with
        # no known state: never "applied", no Undo, Check again only reads.
        self.save("applying", "Undoing the change in FieldPulse…", preview_id=None,
                  applied={**applied, "status": "sending", "op": "undo",
                           "after_updated_at": None},
                  last={"request": request, "response": None, "http_status": None})
        if not self.saved:          # F-132
            return self._gone()
        status, payload, err, delivered = self._put(body)
        last = {"request": request, "http_status": status,
                "response": _clip_response(status, payload) if status is not None else None}
        if not delivered:
            msg = f"Not undone: couldn't reach FieldPulse ({err}). Try again."
            return self.save(state, msg, error=msg, last=last, applied=applied,
                             preview_id=prior_preview)
        after = self._read_back()
        if after is None:
            diffs = ["The estimate couldn't be read back."]
        else:
            try:
                diffs = ef.restore_diffs(snap, after)
            except ValueError:
                diffs = ["The saved copy couldn't be compared."]
        kept = None
        if diffs and not err and after is not None:
            kept = self._excused(applied, snap, after)
            if kept:
                diffs = []          # O3: only what FieldPulse added on Apply and won't clear
        if not diffs and not err:
            undone = {**applied, "status": "undone",
                      "undone_at": datetime.now(timezone.utc).isoformat()}
            done_msg = FILL_UNDONE
            if kept:
                undone["kept_by_fieldpulse"] = kept
                done_msg = FILL_UNDONE_KEPT.format(what=self._field_words(kept))
            if target_cid == self.int_cid:
                return self._preview(after, done_msg, applied=None, last=last, undone=undone)
            # Relinked since: the undone estimate is another customer's; preview the current one.
            self.save("preview", done_msg, applied=None, last=last, undone=undone,
                      estimate=None, plan=None, fingerprint=None, preview_id=None)
            return self.plan(note=done_msg)
        msg = FILL_UNDO_MISMATCH if not err else f"Undo may not have worked ({err}). {FILL_UNDO_MISMATCH}"
        if diffs:
            msg += f" Different: {_diff_text(diffs)}"
        msg += " Press Undo again, or fix it by hand." if after else f" {FILL_FIX_BY_HAND}"
        return self.save("attention", msg, error=msg, last={**last, "diffs": diffs},
                         preview_id=None,
                         applied={**applied, "status": "undo_unclear",
                                  "after_updated_at": ef.fingerprint(after) if after else None})


def _now_iso():
    return datetime.now(timezone.utc).isoformat()
