// Vendor documents display helpers (stage P1b). Pure: no network, no React state.
// Every helper re-guards server JSON (any field can be missing or odd).
import { shortDate } from './format.js'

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

// --- Document names, customer rows, checks, totals (vendor documents UI chunk 2) ------------

// UI-5: a document in plain words: vendor + type ("Onyx Collection order", "Ferguson quote"; an
// "other" / unknown type is left out). No vendor yet (being read, stuck or failed): its file name,
// so the user can tell WHICH PDF (UI-17 / F-225; the status pill says reading / failed); no file
// name either: "New document" while it is read, else "Vendor document".
export function docTitle(doc) {
  const d = doc && typeof doc === 'object' ? doc : {}
  const vendor = typeof d.vendor === 'string' && d.vendor.trim() ? d.vendor.trim() : null
  if (!vendor) {
    const file = typeof d.filename === 'string' && d.filename.trim() ? d.filename.trim() : null
    return file || (BUSY.has(d.status) && !d.stuck ? 'New document' : 'Vendor document')
  }
  const t = typeof d.document_type === 'string' && d.document_type !== 'other' && DOC_TYPE_LABEL[d.document_type]
  return t ? `${vendor} ${t.toLowerCase()}` : vendor
}

// UI-5 + F-220: the names of ONE customer's documents, unique where the data allows. Each id ->
// { title, when, file, name }: title = docTitle; when = shortDate ("Dec 20" / "Today 9:04 AM");
// two documents with the same title on the same day get the time ("Dec 20, 9:04 AM"); still the
// same (same minute, or no date) -> `file` = their file names. `name` = "<title> · <when>"
// (+ " (<file>)") for warnings and the swipe Delete label.
export function docNames(docs, now = new Date()) {
  const list = (Array.isArray(docs) ? docs : []).filter((d) => d && typeof d === 'object' && typeof d.id === 'string')
  const out = new Map()
  for (const d of list) {
    out.set(d.id, { title: docTitle(d), when: shortDate(d.created_at, now), file: null })
  }
  const clashes = (keyOf) => {
    const seen = new Map()
    for (const d of list) {
      const k = keyOf(out.get(d.id))
      seen.set(k, (seen.get(k) || 0) + 1)
    }
    return list.filter((d) => seen.get(keyOf(out.get(d.id))) > 1)
  }
  for (const d of clashes((v) => `${v.title}|${v.when}`)) {
    const t = shortDate(d.created_at, now, true)
    if (t) out.get(d.id).when = t
  }
  for (const d of clashes((v) => `${v.title}|${v.when}`)) {
    const f = typeof d.filename === 'string' && d.filename.trim() ? d.filename.trim() : null
    // The title already IS the file name (no vendor yet): don't repeat it.
    out.get(d.id).file = f && f !== out.get(d.id).title ? f : null
  }
  for (const v of out.values()) {
    v.name = [v.title, v.when].filter(Boolean).join(' \u00b7 ') + (v.file ? ` (${v.file})` : '')
  }
  return out
}

// F-225 / UI-17: a document row's status pill on the customer page (null = none: a done document).
// Stuck = a leftover of a dead worker (it CAN be deleted): "Stuck", red, never "Reading…".
export function docRowStatus(doc) {
  const d = doc && typeof doc === 'object' ? doc : {}
  if (d.status === 'done') return null
  if (BUSY.has(d.status) && d.stuck) return { text: 'Stuck', className: 'pill job-status status-failed' }
  const token = typeof d.status === 'string' ? d.status.replace(/[^a-z_]/g, '') : ''
  return { text: DOC_STATUS_LABEL[d.status] || token || '?', className: `pill job-status status-${token || 'unknown'}` }
}

// F-225: the hint above the customer page's document rows; it never promises a swipe on a row that
// can't be swiped. `isAdmin === false` -> null (the page shows the admin-only note instead).
export const DOC_SWIPE_HINT = 'To delete one, swipe it left or open it.'
export const DOC_READING_HINT = 'A document being read can\u2019t be deleted yet.'
export function docsDeleteHint(docs, isAdmin) {
  const list = (Array.isArray(docs) ? docs : []).filter((d) => d && typeof d === 'object')
  if (isAdmin === false || !list.length) return null
  const can = list.filter(canDeleteDocument).length
  if (can === list.length) return DOC_SWIPE_HINT
  return can ? `${DOC_SWIPE_HINT} ${DOC_READING_HINT}` : DOC_READING_HINT
}

// UI-9: the customers list row's second line: "3 documents · Dec 20".
export function customerRowSummary(it, now = new Date()) {
  const r = it && typeof it === 'object' ? it : {}
  const n = count(r.document_count)
  return [n === null ? null : `${n} document${n === 1 ? '' : 's'}`, shortDate(r.last_upload_at, now)]
    .filter(Boolean).join(' \u00b7 ')
}

// UI-9: at most ONE pill per customers-list row, the most urgent: Needs attention > warnings >
// reading > the FieldPulse list status. { text, className }.
export function customerRowPill(it) {
  const r = it && typeof it === 'object' ? it : {}
  const fp = typeof r.fieldpulse_status === 'string' ? r.fieldpulse_status.replace(/[^a-z_]/g, '') : ''
  const warns = count(r.warn_count) || 0
  const busy = count(r.processing_count) || 0
  if (fp === 'attention') return { text: LIST_STATUS_LABEL.attention, className: 'pill fp-list fp-list-attention' }
  if (warns > 0) return { text: `${warns} warning${warns === 1 ? '' : 's'}`, className: 'pill doc-warn-badge' }
  if (busy > 0) return { text: busy === 1 ? 'Reading\u2026' : `${busy} reading\u2026`, className: 'pill job-status status-processing' }
  return { text: listStatusLabel(fp), className: `pill fp-list fp-list-${Object.hasOwn(LIST_STATUS_LABEL, fp) ? fp : 'not_sent'}` }
}

// UI-7: a document's checks: warnings (then notes) shown one by one; passed checks become ONE
// "N checks passed" line. { shown: [{level, text}], passed: [text] }.
export function checkGroups(checks) {
  const list = (Array.isArray(checks) ? checks : []).filter((c) => c && typeof c === 'object' && !Array.isArray(c))
  const text = (c) => (typeof c.message === 'string' && c.message.trim()) || (typeof c.code === 'string' && c.code.trim()) || DASH
  return {
    shown: [...list.filter((c) => c.level === 'warn'), ...list.filter((c) => c.level !== 'warn' && c.level !== 'ok')]
      .map((c) => ({ level: c.level === 'warn' ? 'warn' : 'info', text: text(c) })),
    passed: list.filter((c) => c.level === 'ok').map(text),
  }
}

// UI-6: printed totals as the last rows of the lines, like a receipt: only the values on the PDF
// (no "Tax —"), Total last and bold. [{ label, value, strong }].
export function totalsRows(totals) {
  const t = totals && typeof totals === 'object' ? totals : {}
  return [['Subtotal', t.subtotal], ['Tax', t.tax], ['Freight', t.freight], ['Total', t.total]]
    .filter(([, v]) => typeof v === 'number' && Number.isFinite(v))
    .map(([label, v]) => ({ label, value: money(v), strong: label === 'Total' }))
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
