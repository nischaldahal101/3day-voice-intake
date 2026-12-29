// Pure helpers for the continuous-scroll lists (lib/useInfiniteList.js; Consultations + Carts).
// No React, no DOM: tested by node --test src/lib/infiniteList.test.mjs.

export const PAGE_SIZE = 50   // one "load more" page
export const MAX_LIMIT = 100  // the server caps `limit` at 100

// Only rows the screens can key: plain objects with a string id.
export function cleanItems(list) {
  return Array.isArray(list)
    ? list.filter((it) => it && typeof it === 'object' && typeof it.id === 'string' && it.id)
    : []
}

// Append a page, dropping rows already shown (a row shifts down a page when newer rows arrive) and
// duplicates inside the page itself. Order: what is shown, then the new rows in server order.
export function appendPage(current, page) {
  const out = cleanItems(current)
  const seen = new Set(out.map((it) => it.id))
  for (const it of cleanItems(page)) {
    if (seen.has(it.id)) continue
    seen.add(it.id)
    out.push(it)
  }
  return out
}

// How many rows a refresh asks for: what is shown, at least one page, at most the server cap.
export function refreshLimit(loaded) {
  const n = Number.isFinite(loaded) ? loaded : 0
  return Math.min(MAX_LIMIT, Math.max(PAGE_SIZE, n))
}

// Merge a refresh (offset 0, `limit` rows) into what is shown, keeping loaded rows and their order.
// - The fresh rows replace the top (new rows appear first; changed rows show their new values).
// - The fresh page reached the end of the list (fewer rows than asked, or offset 0 + rows >= total):
//   it is the whole list, so a shown row missing from it was deleted / no longer matches: dropped.
// - Otherwise rows shown BELOW the last fresh row that was also shown are kept (the refresh did not
//   cover them: e.g. more than 100 loaded, or newer rows pushed them out of the window); a row shown
//   ABOVE it that is missing from the fresh page is gone: dropped.
export function mergeRefresh(current, fresh, { limit, total } = {}) {
  const top = appendPage([], fresh)
  const cur = cleanItems(current)
  const reachedEnd = top.length < (Number.isFinite(limit) ? limit : PAGE_SIZE) ||
    (Number.isFinite(total) && top.length >= total)
  if (reachedEnd) return top
  const freshIds = new Set(top.map((it) => it.id))
  let anchor = -1
  cur.forEach((it, i) => { if (freshIds.has(it.id)) anchor = i })
  return appendPage(top, cur.slice(anchor + 1))
}

// iPhone Contacts style sections by day: "Today", "Yesterday", then "December 2026", ... in the
// device's local time zone. Rows stay in their order (newest first): a section is a run of
// consecutive rows with the same label. A missing / unreadable date goes under "Date unknown".
// -> [{ key, label, items }]
export function sectionLabel(iso, now = new Date()) {
  if (typeof iso !== 'string' || !iso) return 'Date unknown'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return 'Date unknown'
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1)
  if (d >= today) return 'Today' // incl. a clock a little ahead of this device
  if (d >= yesterday) return 'Yesterday'
  return d.toLocaleDateString('en-US', { month: 'long', year: 'numeric' })
}

export function groupByDate(items, dateOf, now = new Date()) {
  const sections = []
  for (const it of cleanItems(items)) {
    const label = sectionLabel(dateOf(it), now)
    const last = sections[sections.length - 1]
    if (last && last.label === label) last.items.push(it)
    else sections.push({ key: `${label}#${sections.length}`, label, items: [it] })
  }
  return sections
}
