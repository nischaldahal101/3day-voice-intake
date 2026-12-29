// Display formatting shared by screens. No network, no state.

const DATE_FORMAT = { month: 'short', day: 'numeric', year: 'numeric' }

// "Nov 3, 2026" from a customer's created_at; null if missing/bad.
// A date-only value ("2026-11-03") is a calendar date: build it as a local
// date so it never shifts a day. A full timestamp is shown in local time.
export function formatCustomerDate(createdAt) {
  if (typeof createdAt !== 'string' || !createdAt) return null
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(createdAt)
  const d = m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : new Date(createdAt)
  if (Number.isNaN(d.getTime())) return null
  return d.toLocaleDateString(undefined, DATE_FORMAT)
}

// S3: what the app shows for a 429 {"error":"rate_limited","retry_after":<s>} answer.
// Never signs out; the user just waits. `retryAfter` = seconds (number or string) or nothing.
export function rateLimitMessage(retryAfter) {
  const s = Number(retryAfter)
  if (!Number.isFinite(s) || s <= 60) return 'Too many requests. Wait a minute and try again.'
  const min = Math.min(60, Math.ceil(s / 60))
  return `Too many requests. Wait ${min} minutes and try again.`
}

// Vendor documents UI-1 (2026-12-29): the parts of a phone row's muted second line
// ("SKU · Qty 2 · details"). Empty values are simply left out: null / false / '' / '—'
// (the old empty-cell dash). Strings are trimmed; anything else (a React node, a number) is kept.
export function cleanMeta(parts) {
  return (Array.isArray(parts) ? parts : []).flatMap((p) => {
    if (p === null || p === undefined || p === false || p === true) return []
    if (typeof p === 'string') {
      const t = p.trim()
      return t && t !== '\u2014' ? [t] : []
    }
    if (typeof p === 'number') return Number.isFinite(p) ? [String(p)] : []
    return [p]
  })
}

// UI-2: Apple Maps search link for an address (opens Maps on an iPhone, the web map elsewhere), or null.
export function mapsHref(address) {
  const a = typeof address === 'string' ? address.trim() : ''
  return a ? `https://maps.apple.com/?q=${encodeURIComponent(a)}` : null
}
