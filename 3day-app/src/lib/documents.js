// Vendor documents display helpers (stage P1b). Pure: no network, no React state.
// Every helper re-guards server JSON (any field can be missing or odd).

export const DASH = '—'

export const DOC_TYPE_LABEL = {
  selection: 'Selection',
  quote: 'Quote',
  order: 'Order',
  receipt: 'Receipt',
  other: 'Other',
}

export const DOC_STATUS_LABEL = {
  queued: 'Waiting',
  processing: 'Reading…',
  done: 'Done',
  failed: 'Failed',
}

const BUSY = new Set(['queued', 'processing'])

// Still being read (and not a stuck leftover from a dead worker).
export function isReading(doc) {
  return !!doc && BUSY.has(doc.status) && !doc.stuck
}

// May this document be deleted now? Same rule as the server (documents_panel._can_delete):
// not while queued/processing, unless stuck. Uses the server's can_delete when present.
export function canDeleteDocument(doc) {
  if (!doc || typeof doc !== 'object') return false
  if (typeof doc.can_delete === 'boolean') return doc.can_delete
  return !BUSY.has(doc.status) || doc.stuck === true
}

// The confirm-dialog text for deleting one document (detail screen and customer page).
export function deleteDocumentPrompt(filename, customerName) {
  const f = typeof filename === 'string' && filename.trim() ? filename : 'unknown'
  const c = typeof customerName === 'string' && customerName.trim() ? customerName : 'none'
  return `Delete ${f}${c === 'none' ? '' : ` (${c})`}?\n\nThis can't be undone.`
}

export function docTypeLabel(t) {
  return (typeof t === 'string' && DOC_TYPE_LABEL[t]) || DOC_TYPE_LABEL.other
}

// Text or "—" (null / empty / non-string).
export function textOr(v) {
  if (typeof v === 'string' && v.trim()) return v
  if (typeof v === 'number' && Number.isFinite(v)) return String(v)
  return DASH
}

// $1,234.56 (up to 3 decimals, as printed on some quotes) or "—".
export function money(v) {
  if (typeof v !== 'number' || !Number.isFinite(v)) return DASH
  return v.toLocaleString('en-US', {
    style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 3,
  })
}

export function qty(v) {
  if (typeof v !== 'number' || !Number.isFinite(v)) return DASH
  return v.toLocaleString('en-US', { maximumFractionDigits: 3 })
}

export function count(v) {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null
}

// --- Phone rows (vendor documents UI-1, 2026-12-29) ----------------------------------------

// "Qty 2" (a known quantity), else null (left out of the row).
export function qtyMeta(v) {
  return typeof v === 'number' && Number.isFinite(v) ? `Qty ${qty(v)}` : null
}

// The price on the right of a row: "$199.00", "$199.00 each" when more than one, else null.
export function unitPriceText(unitPrice, quantity) {
  if (typeof unitPrice !== 'number' || !Number.isFinite(unitPrice)) return null
  const many = typeof quantity === 'number' && Number.isFinite(quantity) && quantity > 1
  return many ? `${money(unitPrice)} each` : money(unitPrice)
}

// A flag as plain words. The server sends words already ("No price yet"); a raw key that slips
// through ("special_order") becomes "Special order" instead of showing the key.
export function flagLabel(f) {
  if (typeof f !== 'string' || !f.trim()) return null
  const t = f.trim()
  if (!/^[a-z0-9]+(_[a-z0-9]+)+$/.test(t)) return t
  const w = t.replace(/_/g, ' ')
  return w.charAt(0).toUpperCase() + w.slice(1)
}

// UI-2: the folded "Material list" header line: "5 items · $2,537.12". The total = quantity x
// unit price of every line that has both (exact cents); lines without them are counted, not guessed:
// "5 items · $2,197.12 + 1 without a price". No lines = "No items".
export function materialListSummary(preview) {
  const p = preview && typeof preview === 'object' ? preview : {}
  const lines = (Array.isArray(p.sections) ? p.sections : [])
    .filter((sec) => sec && typeof sec === 'object' && Array.isArray(sec.lines))
    .flatMap((sec) => sec.lines.filter((l) => l && typeof l === 'object'))
  if (!lines.length) return 'No items'
  let cents = 0
  let priced = 0
  for (const l of lines) {
    const u = l.unit_price
    const q = l.quantity
    if (typeof u === 'number' && Number.isFinite(u) && typeof q === 'number' && Number.isFinite(q)) {
      cents += Math.round(u * q * 100)
      priced += 1
    }
  }
  const n = `${lines.length} item${lines.length === 1 ? '' : 's'}`
  if (!priced) return n
  const total = money(cents / 100)
  const missing = lines.length - priced
  return `${n} \u00b7 ${total}${missing ? ` + ${missing} without a price` : ''}`
}

const SHORT_DATE = { month: 'short', day: 'numeric' }

// UI-3: a document named in a warning: "Onyx Collection order · Dec 20" (vendor + type + upload
// day; the year only when it isn't this year) from the customer page's document row. Without a
// read vendor or a date: the file name, `truncate` = true (the screen cuts it with an ellipsis in
// CSS, never mid-word in the text). `now` is for tests.
export function shortDocName(doc, filename, now = new Date()) {
  const d = doc && typeof doc === 'object' ? doc : {}
  const vendor = typeof d.vendor === 'string' && d.vendor.trim() ? d.vendor.trim() : null
  const at = typeof d.created_at === 'string' ? new Date(d.created_at) : null
  if (vendor && at && !Number.isNaN(at.getTime())) {
    const opts = at.getFullYear() === now.getFullYear() ? SHORT_DATE : { ...SHORT_DATE, year: 'numeric' }
    const type = typeof d.document_type === 'string' && DOC_TYPE_LABEL[d.document_type]
      ? ` ${DOC_TYPE_LABEL[d.document_type].toLowerCase()}` : ''
    return { text: `${vendor}${type} \u00b7 ${at.toLocaleDateString('en-US', opts)}`, truncate: false }
  }
  const f = typeof filename === 'string' && filename.trim() ? filename.trim()
    : (typeof d.filename === 'string' && d.filename.trim() ? d.filename.trim() : 'a document')
  return { text: f, truncate: f !== 'a document' }
}

// FieldPulse status of a customer's combined vendor list (documents_panel.list_status).
export const LIST_STATUS_LABEL = {
  not_sent: 'Not sent',
  dry_run: 'Dry run',
  held: 'Held (dry run)',
  sent: 'Sent',
  attention: 'Needs attention',
  sending: 'Sending…',
}

export function listStatusLabel(key) {
  return (typeof key === 'string' && LIST_STATUS_LABEL[key]) || LIST_STATUS_LABEL.not_sent
}

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)

// Keep auto-refreshing a customers-list row while a document is being read, its
// FieldPulse list is being sent, or a finished document's automatic sync is still on
// its way (server: sync_pending). F-80: reading alone stopped too early.
export function customerRowNeedsRefresh(it) {
  if (!it || typeof it !== 'object') return false
  return num(it.processing_count) > 0 || it.sync_pending === true || it.fieldpulse_status === 'sending'
}

// Same for the customer page (fieldpulse.status instead of fieldpulse_status).
export function customerPageNeedsRefresh(d) {
  if (!d || typeof d !== 'object') return false
  const fp = d.fieldpulse && typeof d.fieldpulse === 'object' ? d.fieldpulse : {}
  return num(d.processing_count) > 0 || d.sync_pending === true || fp.status === 'sending'
}

// #documents (customers), #documents/c/<customer_id>, #documents/<doc_id>, else null.
export function parseDocumentsHash(hash) {
  const h = typeof hash === 'string' ? hash.replace(/^#\/?/, '') : ''
  if (/^documents\/?$/.test(h)) return { view: 'list' }
  const c = /^documents\/c\/([A-Za-z0-9_]{1,64})$/.exec(h)
  if (c) return { view: 'customer', customerId: c[1] }
  const m = /^documents\/([A-Za-z0-9_-]{1,64})$/.exec(h)
  if (m) return { view: 'detail', docId: m[1] }
  return null
}

// --- Onyx order preview (stage O1) ----------------------------------------------------
// The server stores result.onyx only for an Onyx order preview (onyx_order.read): kits
// (one row each; parts are included in the kit, never priced) and add-on items. Money is
// a Decimal string ("1203.57") or null.

export const NO_COST = 'No cost on this PDF'

export const ONYX_PRICE_NOTE = {
  cost: { level: 'ok', text: 'Prices are your cost, as saved from Onyx.' },
  list: { level: 'warn', text: "This PDF shows list prices, not your cost. Save it from Onyx with 'my cost'." },
  none: { level: 'info', text: "This PDF has no prices. Save it from Onyx with 'my cost' to read your cost." },
  unclear: { level: 'warn', text: "Some prices on this PDF aren't labeled as your cost, so they were left out." },
}

const s = (v) => (typeof v === 'string' && v.trim() ? v.trim() : null)
const obj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : {})
const objs = (v) => (Array.isArray(v) ? v.filter((x) => x && typeof x === 'object' && !Array.isArray(x)) : [])

// "1203.57" -> "$1,203.57"; anything else -> "No cost on this PDF".
export function costText(v) {
  const t = s(v)
  if (!t || !/^\d+(\.\d+)?$/.test(t)) return NO_COST
  return money(Number(t))
}

// "Looks like: Corner Seat" / "Type not identified" (same words as the cart page).
export function onyxTypeText(t) {
  return s(t) ? `Looks like: ${s(t)}` : 'Type not identified'
}

// 'Base: 60" x 34", White, Gloss Smooth, curb Low Profile, Center drain. Walls: 84", White, Wavy Tile.'
export function kitSummary(kit) {
  const b = obj(kit && kit.base)
  const w = obj(kit && kit.walls)
  const base = [s(b.size), s(b.color), s(b.finish), s(b.curb) && `curb ${s(b.curb)}`,
    s(b.drain) && `${s(b.drain)} drain`].filter(Boolean)
  const walls = [s(w.height), s(w.color), s(w.style)].filter(Boolean)
  const out = []
  if (base.length) out.push(`Base: ${base.join(', ')}.`)
  if (walls.length) out.push(`Walls: ${walls.join(', ')}.`)
  return out.join(' ') || 'Base and walls not read.'
}

// The "Onyx order" section of a document, or null for any other document.
export function onyxOrderView(result) {
  const r = obj(result)
  if (!r.onyx || typeof r.onyx !== 'object' || Array.isArray(r.onyx)) return null
  const o = r.onyx
  const kind = Object.hasOwn(ONYX_PRICE_NOTE, o.price_kind) ? o.price_kind : 'unclear'
  return {
    jobName: s(o.job_name) || DASH,
    reference: s(o.reference) || DASH,
    po: s(o.po) || DASH,
    priceKind: kind,
    priceNote: ONYX_PRICE_NOTE[kind],
    kits: objs(o.kits).map((k) => ({
      title: s(k.title) || (s(k.kit_id) ? `Kit ${s(k.kit_id)}` : 'Kit'),
      number: s(k.number),
      summary: kitSummary(k),
      cost: costText(k.cost),
      type: onyxTypeText(k.type_guess),
      parts: objs(k.parts).map((p) => s(p.title) || s(p.item)).filter(Boolean),
    })),
    items: objs(o.items).map((it) => {
      const q = typeof it.quantity === 'number' && Number.isFinite(it.quantity) ? it.quantity : null
      return {
        title: s(it.title) || s(it.item_no) || 'Item',
        number: s(it.number),
        itemNo: s(it.item_no),
        colorFinish: [s(it.color), s(it.finish)].filter(Boolean).join(' ') || DASH,
        qty: q === null ? DASH : String(q),
        cost: costText(it.cost),
        perPieceUnclear: q !== null && q > 1 && s(it.cost) !== null && !s(it.unit_cost),
        type: onyxTypeText(it.type_guess),
      }
    }),
    totalCost: s(o.order_total_cost) ? costText(o.order_total_cost) : NO_COST,
    // F-139: kits/items couldn't be read: the reader's raw lines, evidence only (not checked,
    // not in the material list).
    linesAsRead: objs(o.lines_as_read),
  }
}
