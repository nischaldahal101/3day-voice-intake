// Display formatting shared by screens. No network, no state.
import { BRANCH_TZ } from './admin.js'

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
// Up to an hour: minutes, rounded up. Longer (the AI summary's daily budget answers up to a day,
// AI-1): hours, rounded up, at most 24.
export function rateLimitMessage(retryAfter) {
  const s = Number(retryAfter)
  if (!Number.isFinite(s) || s <= 60) return 'Too many requests. Wait a minute and try again.'
  if (s <= 3600) return `Too many requests. Wait ${Math.ceil(s / 60)} minutes and try again.`
  const h = Math.min(24, Math.ceil(s / 3600))
  return `Too many requests. Wait ${h} hours and try again.`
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

// Vendor documents UI-5 (chunk 2): a short date for lists, like Mail, in the branch timezone:
// today = "Today 9:04 AM"; this year = "Dec 20"; another year = "Dec 20, 2025". `withTime` adds the
// time to a day ("Dec 20, 9:04 AM"; used to tell two documents of the same day apart, F-220).
// null for a missing / bad value. `now` is for tests.
const DAY_KEY = { timeZone: BRANCH_TZ, year: 'numeric', month: '2-digit', day: '2-digit' }
const TIME = { timeZone: BRANCH_TZ, hour: 'numeric', minute: '2-digit' }
export function shortDate(iso, now = new Date(), withTime = false) {
  if (typeof iso !== 'string' || !iso) return null
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return null
  const n = now instanceof Date && !Number.isNaN(now.getTime()) ? now : new Date()
  const key = (x) => x.toLocaleDateString('en-CA', DAY_KEY)
  const time = d.toLocaleTimeString('en-US', TIME)
  if (key(d) === key(n)) return `Today ${time}`
  const sameYear = key(d).slice(0, 4) === key(n).slice(0, 4)
  const day = d.toLocaleDateString('en-US', sameYear
    ? { timeZone: BRANCH_TZ, month: 'short', day: 'numeric' }
    : { timeZone: BRANCH_TZ, month: 'short', day: 'numeric', year: 'numeric' })
  return withTime ? `${day}, ${time}` : day
}

// UI-19: a printed calendar date "2026-12-01" -> "Dec 1, 2026" (a plain day: no timezone shift, so it
// never moves a day). Anything else (a partial date, "12/01/2026", text) is returned as printed;
// null / empty -> null.
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
export function calendarDate(s) {
  if (typeof s !== 'string' || !s.trim()) return null
  const v = s.trim()
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v)
  if (!m) return v
  const y = Number(m[1]); const mo = Number(m[2]); const d = Number(m[3])
  const days = new Date(Date.UTC(y, mo, 0)).getUTCDate()
  if (mo < 1 || mo > 12 || d < 1 || d > days) return v
  return `${MONTHS[mo - 1]} ${d}, ${y}`
}
