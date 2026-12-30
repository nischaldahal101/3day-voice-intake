// Ferguson carts display helpers (stage E2). Pure: no network, no React state.
// Every helper re-guards server JSON (any field can be missing or odd). Money comes
// from the server as decimal STRINGS ("1502.76"), never floats.

export const DASH = '—'
export const OTHER_ROOM = 'Other'

export const CART_STATUS_LABEL = {
  needs_customer: 'Needs customer',
  linked: 'Linked',
  sent: 'Sent',
}

export function cartStatusLabel(s) {
  return (typeof s === 'string' && CART_STATUS_LABEL[s]) || 'Unknown'
}

// List/detail badge (E3): "Linked: <name>" when linked to a named customer, else the label.
export function cartBadge(status, customerName) {
  const name = typeof customerName === 'string' ? customerName.trim() : ''
  if ((status === 'linked' || status === 'sent') && name) return `Linked: ${name}`
  return cartStatusLabel(status)
}

// The match line under the customer card (E3). The server's reason when there is one.
export function matchText(d) {
  if (!d || typeof d !== 'object') return null
  const reason = typeof d.match_reason === 'string' && d.match_reason.trim() ? d.match_reason.trim() : null
  if (d.match_state === 'pending') return reason || 'Looking for a matching FieldPulse customer…'
  if (reason) return reason
  return d.status === 'needs_customer' ? 'Not matched yet.' : null
}

// The detail reloads itself while the automatic match is running.
export function matchPending(d) {
  return !!d && typeof d === 'object' && d.status === 'needs_customer' && d.match_state === 'pending'
}

// #carts (list), #carts/<cart_id> (detail), else null.
export function parseCartsHash(hash) {
  const h = typeof hash === 'string' ? hash.replace(/^#\/?/, '') : ''
  if (/^carts\/?$/.test(h)) return { view: 'list' }
  const m = /^carts\/(cart_[0-9a-f]{12})$/.exec(h)
  if (m) return { view: 'detail', cartId: m[1] }
  return null
}

const AMOUNT = /^\d{1,12}(\.\d{1,4})?$/

// "1502.76" -> integer cents (1502.76 -> 150276), else null. Strings only.
export function toCents(v) {
  if (typeof v !== 'string' || !AMOUNT.test(v.trim())) return null
  const [whole, frac = ''] = v.trim().split('.')
  return Number(whole) * 100 + Math.round(Number((frac + '0000').slice(0, 4)) / 100)
}

function fmtCents(cents) {
  return (cents / 100).toLocaleString('en-US', {
    style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2,
  })
}

// "$1,502.76" or "—".
export function cartMoney(v) {
  const c = toCents(v)
  return c === null ? DASH : fmtCents(c)
}

function qtyOf(q) {
  return typeof q === 'number' && Number.isInteger(q) && q >= 1 ? q : null
}

// quantity x unit price, exact in cents; "—" when either is unreadable.
export function lineTotal(quantity, unitPrice) {
  const q = qtyOf(quantity)
  const c = toCents(unitPrice)
  return q === null || c === null ? DASH : fmtCents(q * c)
}

export function qtyText(q) {
  const n = qtyOf(q)
  return n === null ? DASH : String(n)
}

// "Brand Model" (either part may be missing).
export function itemTitle(it) {
  if (!it || typeof it !== 'object') return DASH
  const parts = [it.brand, it.model].filter((p) => typeof p === 'string' && p.trim())
  return parts.length ? parts.join(' ') : DASH
}

// The line's product type (E4 layout: FieldPulse title "<Type> - <Room>"). `typesInfo` is the
// cart's item_types marker: null = not decided yet (the worker decides right before the first
// send) -> { text: DASH }; decided but no type for this line -> flagged.
export const TYPE_UNKNOWN = "Type couldn't be identified"
export function itemTypeView(it, typesInfo) {
  if (!typesInfo || typeof typesInfo !== 'object') return { text: DASH, flag: false }
  const t = it && typeof it.item_type === 'string' ? it.item_type.trim() : ''
  return t ? { text: t, flag: false } : { text: TYPE_UNKNOWN, flag: true }
}

// Items grouped by room, rooms in the order they first appear; no room -> "Other".
export function groupByRoom(items) {
  const groups = []
  const byRoom = new Map()
  for (const it of Array.isArray(items) ? items : []) {
    if (!it || typeof it !== 'object' || Array.isArray(it)) continue
    const room = typeof it.room === 'string' && it.room.trim() ? it.room.trim() : OTHER_ROOM
    if (!byRoom.has(room)) {
      const g = { room, items: [] }
      byRoom.set(room, g)
      groups.push(g)
    }
    byRoom.get(room).items.push(it)
  }
  return groups
}

// Only plain https links are rendered as links (never javascript:, data:, ...).
export function safeLink(url) {
  if (typeof url !== 'string') return null
  try {
    const u = new URL(url)
    return u.protocol === 'https:' ? u.href : null
  } catch (_) {
    return null
  }
}

export function count(v) {
  return typeof v === 'number' && Number.isInteger(v) && v >= 0 ? v : null
}

// "2026-12-10" -> "12/10/2026" (dates only; anything else as given or "—").
export function expiryText(v) {
  if (typeof v !== 'string' || !v.trim()) return DASH
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v.trim())
  return m ? `${m[2]}/${m[3]}/${m[1]}` : v
}

export function deleteCartPrompt(projectName) {
  const p = typeof projectName === 'string' && projectName.trim() ? projectName : 'unknown'
  return `Delete the cart "${p}"?\n\nThis can't be undone.`
}

// E4 (retired 2026-11-22): an old cart's last "new draft estimate + material list" record,
// shown read-only in troubleshooting. carts_panel.fp_state -> short label.
export const FP_STATE_LABEL = {
  not_sent: 'Not sent',
  queued: 'Queued',
  sending: 'Sending…',
  dry_run: 'Dry run',
  held: 'Held (dry run)',
  sent: 'Sent',
  attention: 'Needs attention',
  refused: 'Needs fixing',
  superseded: 'Replaced by a newer cart',
}

export function fpStateLabel(key) {
  return (typeof key === 'string' && FP_STATE_LABEL[key]) || FP_STATE_LABEL.not_sent
}

// ---- E6: fill the customer's existing estimate --------------------------------------------
// The server's `fill` view (carts_panel._fill_view): state = not_filled | working | preview |
// applied | attention, plus busy, estimate, candidates, plan, applied, can_* flags.

export const FILL_STATE_LABEL = {
  not_filled: 'Not filled',
  working: 'Checking…',
  preview: 'Preview ready',
  applied: 'Applied',
  attention: 'Needs attention',
}

export function fillStateLabel(key) {
  return (typeof key === 'string' && FILL_STATE_LABEL[key]) || FILL_STATE_LABEL.not_filled
}

export function fillOf(d) {
  return d && typeof d === 'object' && d.fill && typeof d.fill === 'object' ? d.fill : {}
}

// The detail keeps reloading while a fill job is queued or running.
export function fillBusy(f) {
  return !!f && typeof f === 'object' && (f.busy === true || f.state === 'working')
}

// Plain words for the plan's flags.
export const FLAG_TEXT = {
  quantity_differs: 'Quantity differs from the estimate (not changed)',
  kept_text: 'Your text kept; ours added below',
  no_price: 'No price, so your cost is unchanged',
  already_filled: 'Already filled in',
  remembered: 'Placed like last time',
}

export function flagTexts(flags) {
  return (Array.isArray(flags) ? flags : [])
    .filter((f) => typeof f === 'string')
    .map((f) => FLAG_TEXT[f] || f)
}

// "$300.00 → $412.50", "$300.00" (unchanged) or "—".
export function costChangeText(oldCost, newCost, changes) {
  const o = cartMoney(oldCost)
  const n = cartMoney(newCost)
  return changes && n !== DASH ? `${o} → ${n}` : o
}

// "Bathroom Estimate Template 2026_02_10 (Accepted, $18,500.00)".
export function estimateLabel(est) {
  if (!est || typeof est !== 'object') return DASH
  const title = typeof est.title === 'string' && est.title.trim() ? est.title.trim() : `Estimate ${est.id ?? ''}`.trim()
  const bits = [typeof est.status === 'string' ? est.status : null, est.total != null ? cartMoney(String(est.total)) : null]
    .filter((b) => b && b !== DASH)
  return bits.length ? `${title} (${bits.join(', ')})` : title
}

// UI-3: the Fill card's subtitle: "Master Bath Remodel Estimate · Accepted · $24,850.50", or null.
export function estimateLine(est) {
  if (!est || typeof est !== 'object') return null
  const title = typeof est.title === 'string' && est.title.trim() ? est.title.trim() : `Estimate ${est.id ?? ''}`.trim()
  const status = typeof est.status === 'string' && est.status.trim() ? est.status.trim() : null
  const total = est.total != null ? cartMoney(String(est.total)) : null
  return [title, status, total && total !== DASH ? total : null].filter(Boolean).join(' \u00b7 ')
}

// UI-3: the write mode in plain words (only when it matters: live = nothing shown).
export const FILL_MODE_NOTE = {
  dry_run: 'Dry run: nothing is sent.',
  test_customer_only: 'Test mode: only the test customer is changed.',
  off: 'Writing is off: nothing is sent.',
}
export function fillModeNote(mode) {
  return (typeof mode === 'string' && FILL_MODE_NOTE[mode]) || null
}

// UI-3: the server's commission notice (fieldpulse_sync.FILL_COMMISSION_NOTE) as one short line;
// any other notice is shown as sent.
export const COMMISSION_NOTICE = 'FieldPulse will set a commission recipient when the estimate is saved.'
export function fillNoticeText(notice) {
  const t = typeof notice === 'string' ? notice.trim() : ''
  if (!t) return null
  return t === COMMISSION_NOTICE ? 'FieldPulse will set the commission recipient on save.' : t
}

// UI-15: the preview message without its "Preview ready" opening (the pill already says it):
// "Preview ready: 1 product needs you to pick its line." -> "1 product needs you to pick its line."
// Only the opening is cut; every other word (and every other message) is shown as sent.
export function fillMessageText(message) {
  const t = typeof message === 'string' ? message.trim() : ''
  const m = /^Preview ready[:.]\s*(\S[\s\S]*)$/.exec(t)
  if (!m) return t || null
  return m[1].charAt(0).toUpperCase() + m[1].slice(1)
}

// "Testbrand TB-100 (Master Bath)".
export function productLabel(p) {
  if (!p || typeof p !== 'object') return DASH
  const name = typeof p.name === 'string' && p.name.trim() ? p.name.trim() : DASH
  const room = typeof p.room === 'string' && p.room.trim() ? ` (${p.room.trim()})` : ''
  return name + room
}

// E6b: the AI's guess for a product, shown next to it in the Fill card.
export function typeGuessText(p) {
  const t = p && typeof p === 'object' && typeof p.item_type === 'string' ? p.item_type.trim() : ''
  return t ? `Looks like: ${t}` : 'Type not identified'
}

// E6b: the "Which line?" options for one ambiguous product: its own candidates first
// ("Suggested"), then every other fillable line of the plan (plan.lines; the server already
// left out the Final Price Adjustment). A plan stored before E6b has no lines: suggested only.
export function lineOptions(plan, entry) {
  const ok = (c) => c && typeof c === 'object' && typeof c.key === 'string' && c.key
  const suggested = (entry && Array.isArray(entry.candidates) ? entry.candidates : []).filter(ok)
  const seen = new Set(suggested.map((c) => c.key))
  const all = plan && Array.isArray(plan.lines) ? plan.lines.filter(ok) : []
  return { suggested, others: all.filter((c) => !seen.has(c.key)) }
}

// Fill card before/after table (2026-12-29, UI only; round 2: F-227..F-229). One line of a template text ->
// {label, mark, gap, value} or null: "Base Size- 60\" x 36\"", "Drain-", "Onyx accessories:". The separator
// (- : – —) must be followed by a space or the end of the line, so "Self-closing" / "3-day" are plain text;
// a label is a few words of letters (max 4 words, 30 chars). mark = the label + separator exactly as
// written, gap = the spaces before the value; value '' = the label with nothing after it ("Blank").
const LABEL_LINE = /^(([A-Za-z][A-Za-z '&/().]{0,29}?)\s*[-:\u2013\u2014])(?:(\s+)(.*))?$/
// A second "Label- " inside a value (several labels on one line, F-228).
const INNER_LABEL = /(?:^|\s)[A-Za-z][A-Za-z '&/().]{0,29}?\s*[-:\u2013\u2014](?:\s|$)/
function labelLine(line) {
  const m = LABEL_LINE.exec(line)
  if (!m) return null
  const label = m[2].trim()
  if (!label || label.split(/\s+/).length > 4) return null
  const value = m[4] || ''
  // mark = label + separator as written; gap = the spaces before the value ('' when there is none).
  return { label, mark: m[1], gap: value ? m[3] : '', value }
}

// Lines of a text for the table, or null when the table can't show the text exactly: a blank line inside
// it, an indented line, or a value holding another label. Line ends: CRLF = LF, end-of-line spaces and
// leading / trailing empty lines ignored (the server ignores them too).
function tableLines(text) {
  const lines = (typeof text === 'string' ? text : '').replace(/\r\n?/g, '\n').split('\n').map((l) => l.trimEnd())
  while (lines.length && !lines[0]) lines.shift()
  while (lines.length && !lines[lines.length - 1]) lines.pop()
  const seen = new Map()
  const out = []
  for (const line of lines) {
    if (!line || /^\s/.test(line)) return null
    const p = labelLine(line)
    if (p && INNER_LABEL.test(p.value)) return null
    const prev = out[out.length - 1]
    // UI-33: a label with nothing after it, followed by lines without a label, is a heading with its items
    // ("Onyx accessories:" + "- 1 x Corner Seat ..."): ONE row whose value is those lines (line breaks kept).
    if (!p && prev && prev.label !== null && (prev.heading || prev.value === '')) {
      prev.value = prev.heading ? prev.value + '\n' + line : line
      prev.heading = true
      continue
    }
    const base = p ? 'l:' + p.label.toLowerCase().replace(/\s+/g, ' ') : 't:' + line
    const n = (seen.get(base) || 0) + 1
    seen.set(base, n)
    out.push({ key: `${base}#${n}`, label: p ? p.label : null, mark: p ? p.mark : '', gap: p ? p.gap : '',
      value: p ? p.value : line, heading: false })
  }
  return out
}

// Before / after rows for one planned line: [{label, now, after, changed}] in the new text's order, then the
// lines only in the old text. now / after: the value ('' = blank, e.g. "Drain-") or null = the line isn't
// there on that side; a line on one side only is always changed (F-227). label null = a line without a
// label (now / after = the whole line). Rows blank on both sides and unchanged are left out (UI-28).
// A heading ("Onyx accessories:" + item lines without a label) is one row; its value = the item lines (UI-33).
// null = show the two texts as they are instead: free text (no "Label- value" line at all), or a difference
// the table can't show (F-228 several labels on one line; F-229 the same label written differently, e.g.
// "Color:" vs "Color-" or "BRAND" vs "Brand", lines in another order, blank / indented lines). Rule:
// every difference between the two texts is either a visible row or the plain two-block view.
export function compareRows(oldText, newText) {
  const olds = tableLines(oldText)
  const news = tableLines(newText)
  if (!olds || !news) return null
  if (![...olds, ...news].some((r) => r.label !== null)) return null
  const oldBy = new Map(olds.map((r) => [r.key, r]))
  const newBy = new Map(news.map((r) => [r.key, r]))
  const shared = news.filter((n) => oldBy.has(n.key))
  // Same label written differently (separator, case, spaces; the gap only when both sides have a value on
  // the label's line). A heading on one side and the same value on the label's line on the other
  // ("Seat:\n- 1 x A" vs "Seat: - 1 x A") would look unchanged: two blocks (UI-33).
  if (shared.some((n) => {
    const o = oldBy.get(n.key)
    if (o.mark !== n.mark) return true
    if (o.heading !== n.heading) return o.value === n.value
    return !o.heading && o.value && n.value && o.gap !== n.gap
  })) return null
  const sharedOld = olds.filter((o) => newBy.has(o.key))
  if (shared.some((n, i) => sharedOld[i].key !== n.key)) return null
  const row = (label, now, after) => ({ label, now, after, changed: now === null || after === null || now !== after })
  const rows = news.map((n) => {
    const o = oldBy.get(n.key)
    return row(n.label, o ? o.value : null, n.value)
  })
  for (const o of olds) if (!newBy.has(o.key)) rows.push(row(o.label, o.value, null))
  return rows.filter((r) => r.changed || r.now !== '')
}

// F-230 / UI-32: the card's planned change is what IS on the estimate (columns "Before" / "After") only when
// the plan was really written: raw_state 'applied' (verified; not 'applying', which is also an Undo in flight, F-232). Never while Apply
// is offered (failed / refused keep can_apply: nothing was written). Every other state (preview, dry_run,
// failed, refused, attention, off, restored, ...) = "Now" / "After Apply".
export function fillPlanWritten(f) {
  if (!f || typeof f !== 'object' || f.can_apply) return false
  return f.raw_state === 'applied'  // F-232: 'applying' is also an Undo in flight
}

// UI-27: kept text = the old text, a blank line, then the block we add (estimate_fill._new_description:
// old.rstrip() + "\n\n" + block). -> the added part, or null when the new text isn't built that way
// (then the card shows the whole final text).
export function addedBelow(oldText, newText) {
  const norm = (t) => (typeof t === 'string' ? t : '').replace(/\r\n?/g, '\n')
  const kept = norm(oldText).trimEnd()
  const next = norm(newText)
  if (!kept || !next.startsWith(kept + '\n\n')) return null
  const added = next.slice(kept.length + 2)
  return added.trim() ? added : null
}

// "Cabinet line" key -> "Faucet - Bathroom (Mechanicals / Subcontracts)".
export function lineLabel(c) {
  if (!c || typeof c !== 'object') return DASH
  const t = typeof c.title === 'string' && c.title.trim() ? c.title.trim() : 'Line'
  const g = typeof c.line_title === 'string' && c.line_title.trim() ? ` (${c.line_title.trim()})` : ''
  return t + g
}

export function applyPrompt(est, count) {
  const n = typeof count === 'number' && count >= 0 ? count : 0
  return `Change ${n} line(s) on this estimate in FieldPulse?\n\n` +
    `Estimate: ${estimateLabel(est)}\n\n` +
    'Only the line text and your cost ("my price") change. The customer price, quantities and ' +
    'the total stay the same; the app checks the total afterwards and puts the estimate back ' +
    'if anything else moved. You can Undo it from this page.'
}

// applied = d.fill.applied: the estimate the change was made on (after a relink that is NOT
// d.fill.estimate, F-123), plus the customer it was for.
export function undoPrompt(applied) {
  const a = applied && typeof applied === 'object' ? applied : {}
  const est = a.estimate && typeof a.estimate === 'object' ? a.estimate
    : (a.estimate_id != null ? { id: a.estimate_id } : null)
  const who = typeof a.customer_name === 'string' && a.customer_name.trim() ? a.customer_name.trim() : null
  return 'Undo the change on this estimate?\n\n' +
    `Estimate: ${estimateLabel(est)}\n` + (who ? `Customer: ${who}\n` : '') + '\n' +
    'It is put back exactly as it was before Apply. If someone changed it since (status, ' +
    "lines, prices or text), the app won't undo it (do it by hand in FieldPulse)."
}

// F-134: the "Fix it by hand" view (an earlier write that can't be confirmed or was edited
// since). Names the estimate that write was on and promises only what is true: no automatic
// Undo for it. A new preview (maybe another estimate) can still be applied.
export function fixByHandText(applied) {
  const a = applied && typeof applied === 'object' ? applied : {}
  const e = a.estimate && typeof a.estimate === 'object' ? a.estimate : {}
  const id = e.id ?? a.estimate_id
  const label = typeof e.title === 'string' && e.title.trim() ? e.title.trim()
    : (id != null ? `Estimate ${id}` : 'the estimate')
  // R6: what was changed in FieldPulse since (plain words from the server), when known.
  const what = Array.isArray(a.edited_changes)
    ? a.edited_changes.filter((c) => typeof c === 'string' && c.trim()).map((c) => c.trim()) : []
  const changed = what.length
    ? `It was changed in FieldPulse after the app filled it: ${what.slice(0, 5).join('; ')}` +
      (what.length > 5 ? `; and ${what.length - 5} more.` : '.') + ' '
    : ''
  return changed + `The app can't undo its earlier change to ${label} automatically. ` +
    'Fix it by hand in FieldPulse if needed. Before the app changed it, these lines were:'
}

// F-110 (kept for E6): every link (automatic match or manual) queues a preview, but a linked
// cart with NO fill record yet = that preview is still to come, so the detail waits for it.
// O2: an Onyx vendor document the server says can fill (fill_eligible) waits the same way
// (its preview is queued after the read).
export function autoFillExpected(d) {
  if (!d || typeof d !== 'object' || (d.status !== 'linked' && d.fill_eligible !== true)) return false
  const f = d.fill && typeof d.fill === 'object' ? d.fill : null
  if (!f) return true
  return f.raw_state == null && f.updated_at == null && !f.problem
}

// The detail waits on the worker (one bounded wait per fill record) when a fill job is
// queued/running or a preview is expected.
export function shouldWaitForFill(d) {
  if (!d || typeof d !== 'object') return false
  return fillBusy(fillOf(d)) || autoFillExpected(d)
}

export const FILL_WAIT_MAX_POLLS = 40 // ~2 min at 3 s

// The record a wait watches (state + updated_at). F-112: ONE polling budget per record: the
// screen remembers the key of every record any wait has seen and an automatic wait never
// starts again for a remembered key.
export function waitKey(d) {
  const f = fillOf(d)
  return `${f.state}|${f.updated_at}`
}

// A new automatic wait for this detail, or null. `seen` = every record key any wait has seen
// (a Set; a single key string is accepted too).
export function autoFillWait(d, seen) {
  if (!shouldWaitForFill(d)) return null
  const key = waitKey(d)
  const known = seen instanceof Set ? seen.has(key) : key === seen
  return known ? null : { since: fillOf(d).updated_at ?? null, polls: 0, errors: 0, auto: true, key }
}

// A wait after a button press or a link (the caller knows a job was just queued).
export function fillWait(d, auto = false) {
  return { since: fillOf(d).updated_at ?? null, polls: 0, errors: 0, auto, key: waitKey(d) }
}

// F-113: a reload that fails still counts as a poll and the wait goes on; after
// FILL_WAIT_MAX_ERRORS failures IN A ROW it stops with a visible note.
export const FILL_WAIT_MAX_ERRORS = 3

// One reload during a wait -> { done, polls, errors, note }. Done when the record changed and
// is no longer busy, after FILL_WAIT_MAX_POLLS reloads, or after FILL_WAIT_MAX_ERRORS failed
// reloads in a row.
export function fillWaitStep(wait, data, error = null) {
  const polls = (wait && wait.polls ? wait.polls : 0) + 1
  if (error) {
    const errors = (wait && wait.errors ? wait.errors : 0) + 1
    if (errors >= FILL_WAIT_MAX_ERRORS || polls >= FILL_WAIT_MAX_POLLS) {
      const why = (error && error.message) || String(error)
      return { done: true, polls, errors,
        note: `Couldn't check the estimate status (${why}). Press Refresh to see the latest.` }
    }
    return { done: false, polls, errors, note: null }
  }
  const f = fillOf(data)
  if ((f.updated_at ?? null) !== (wait ? wait.since : null) && !fillBusy(f)) {
    return { done: true, polls, errors: 0, note: f.state === 'attention' ? 'Finished with a problem (see above).' : null }
  }
  if (polls >= FILL_WAIT_MAX_POLLS) {
    return { done: true, polls, errors: 0,
      note: wait && wait.auto ? null : 'Still waiting for the worker. Refresh this page in a minute.' }
  }
  return { done: false, polls, errors: 0, note: null }
}

// Cart page "Items" (vendor documents UI chunk 2): one phone row per cart line, like the material
// list. title = brand (else the model); amount = line total (qty x price), else the unit price, else
// null (the screen shows "No price"); meta = model · Qty 2 · $199.00 each · finish · Looks like: X
// (empty values left out); `flag` = TYPE_UNKNOWN once the types were decided and this line has none.
export function cartItemRow(it, typesInfo) {
  const r = it && typeof it === 'object' && !Array.isArray(it) ? it : {}
  const t = (v) => (typeof v === 'string' && v.trim() ? v.trim() : null)
  const brand = t(r.brand)
  const model = t(r.model)
  const q = qtyOf(r.quantity)
  const unit = toCents(r.unit_price)
  const type = itemTypeView(r, typesInfo)
  return {
    // UI-16: brand + model as the title (four Kohler items must not all read "Kohler").
    title: [brand, model].filter(Boolean).join(' ') || 'Item',
    // F-224: no readable quantity -> the unit price says "each", so it isn't read as the line total.
    amount: q !== null && unit !== null ? fmtCents(q * unit) : (unit !== null ? `${fmtCents(unit)} each` : null),
    meta: [q !== null ? `Qty ${q}` : null,
      q !== null && q > 1 && unit !== null ? `${fmtCents(unit)} each` : null,
      t(r.finish), !type.flag && type.text !== DASH ? `Looks like: ${type.text}` : null].filter(Boolean),
    flag: type.flag ? type.text : null,
  }
}
