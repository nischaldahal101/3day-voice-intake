import { useCallback, useEffect, useRef, useState } from 'react'
import { MAX_LIMIT, PAGE_SIZE, appendPage, cleanItems, mergeRefresh, patchItem, refreshLimit, replayEdits } from './infiniteList.js'

// Continuous scrolling for an offset-paged list (Consultations, Carts), iPhone Contacts style.
//
//   const list = useInfiniteList(({ offset, limit }) => fetchX({ ..., offset, limit }), [q, fp], opts)
//   list.items      rows shown (null until the first page arrived), de-duplicated by id
//   list.total      the server's total;  list.hasMore = items.length < total
//   list.meta       the last response without `items` (counts, labels, truncated, ...)
//   list.loading    a request is in flight (only ONE at a time)
//   list.error      the first page / last refresh failed (rows already shown stay)
//   list.moreError  the last "load more" failed: no automatic retry until list.loadMore() is called
//   list.loadMore() next page of 50, appended;  list.reload() refresh what is SHOWN (offset 0,
//                   limit = rows shown, 50..100; rows below the first 100 are kept as they are)
//   list.removeItem(id) drop a row at once (after a delete; follow with reload())
//   list.updateItem(id, patch) change a shown row at once (after a rename; follow with reload())
//                   Both are kept as local edits until a request that STARTED after them answered:
//                   a response already in flight is older than the edit, so the edit is applied
//                   again on its rows (F-238: a stale refresh never brings the old name back; a
//                   failed follow-up refresh leaves the edited rows as they are).
//   list.sentinelRef  ref for an element after the last row: in view (600 px early) = loadMore()
//   list.observing  false where IntersectionObserver is missing: show a "Load more" button
//   list.snapshot() {count, scrollY} to give back as opts.restore when coming back to the list
//
// opts: { restore: {count, scrollY} (first load fetches that many rows in chunks of 100, then
// scrolls there once), autoRefreshMs (refresh every N ms after the last request settled) }.
// A change of `deps` (search, filter) starts over at the first page; any late response of the
// earlier search is dropped.
export function useInfiniteList(fetchPage, deps, opts = {}) {
  const [state, setState] = useState({ items: null, total: 0, meta: {}, error: null, moreError: null })
  const [loading, setLoading] = useState(false)
  const [settled, setSettled] = useState(0)
  const fetchRef = useRef(fetchPage)
  fetchRef.current = fetchPage
  const stateRef = useRef(state)
  stateRef.current = state
  const gen = useRef(0)            // bumped on every deps change: older responses are dropped
  const busy = useRef(false)
  const wantRefresh = useRef(false) // a refresh asked for while a request ran
  const edits = useRef([])          // local edits [{seq, id, patch|remove}] not yet covered by a response
  const editSeq = useRef(0)
  const visible = useRef(false)     // the sentinel is (nearly) in view
  const restore = useRef(opts.restore && Number.isFinite(opts.restore.count) ? opts.restore : null)
  const scrollTo = useRef(null)
  const mounted = useRef(true)
  const [observing] = useState(() => typeof window !== 'undefined' && 'IntersectionObserver' in window)

  const run = useCallback(async (kind) => {
    if (busy.current) {
      if (kind === 'refresh') wantRefresh.current = true
      return
    }
    const cur = stateRef.current
    if (kind === 'more' && (!cur.items || cur.items.length >= cur.total)) return
    if (kind === 'refresh' && !cur.items) kind = 'first'
    busy.current = true
    const myGen = gen.current
    const since = editSeq.current // edits after this are unknown to this request's response
    setLoading(true)
    let next = null
    try {
      if (kind === 'first') {
        // Back from a detail: fetch as many rows as were shown (100 per request), then scroll there.
        const want = restore.current ? Math.max(PAGE_SIZE, restore.current.count) : PAGE_SIZE
        let items = []
        let d = null
        do {
          d = await fetchRef.current({ offset: items.length, limit: Math.min(MAX_LIMIT, want - items.length) })
          if (myGen !== gen.current) return
          const before = items.length
          items = appendPage(items, d.items)
          if (items.length === before) break // nothing new: never loop on a misbehaving server
        } while (items.length < want && items.length < total(d))
        if (restore.current) { scrollTo.current = restore.current.scrollY; restore.current = null }
        next = { items, total: total(d), meta: meta(d), error: null, moreError: null }
      } else if (kind === 'more') {
        const d = await fetchRef.current({ offset: cur.items.length, limit: PAGE_SIZE })
        if (myGen !== gen.current) return
        const now = stateRef.current
        const items = appendPage(now.items, d.items)
        // Nothing new (rows deleted meanwhile, or 50+ new rows shifted this page back onto rows
        // already shown): stop here instead of asking again forever; the next refresh brings the
        // new rows in on top and the real total back.
        const t = items.length === now.items.length ? items.length : total(d)
        next = { ...now, items, total: t, meta: meta(d), moreError: null }
      } else {
        const limit = refreshLimit(cur.items.length)
        const d = await fetchRef.current({ offset: 0, limit })
        if (myGen !== gen.current) return
        const now = stateRef.current
        next = { ...now, items: mergeRefresh(now.items, d.items, { limit, total: total(d) }),
          total: total(d), meta: meta(d), error: null }
      }
      // Edits made while this request was out: apply them again on the response's rows.
      const r = replayEdits(next.items, edits.current, since)
      next = { ...next, items: r.items, total: Math.max(0, next.total - r.removed) }
      // A first page / refresh that started after an edit already shows it: no need to keep it.
      if (kind !== 'more') edits.current = edits.current.filter((ed) => ed.seq > since)
    } catch (e) {
      if (myGen !== gen.current) return
      const msg = (e && e.message) || String(e)
      next = kind === 'more' ? { ...stateRef.current, moreError: msg } : { ...stateRef.current, error: msg }
    }
    if (myGen !== gen.current) return
    busy.current = false
    if (!mounted.current) return
    stateRef.current = next
    setState(next)
    setLoading(false)
    setSettled((n) => n + 1)
  }, [])

  // Search / filter changed (and on mount): start over.
  useEffect(() => {
    gen.current += 1
    busy.current = false
    wantRefresh.current = false
    edits.current = []
    // meta (e.g. the filter counts) stays until the new first page replaces it: no flicker.
    const empty = { items: null, total: 0, meta: stateRef.current.meta || {}, error: null, moreError: null }
    stateRef.current = empty
    setState(empty)
    run('first')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)

  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])

  // After every request: a refresh asked for meanwhile, else keep filling while the end is in view.
  useEffect(() => {
    if (!settled || busy.current) return
    if (wantRefresh.current) { wantRefresh.current = false; run('refresh'); return }
    const s = stateRef.current
    if (visible.current && s.items && !s.error && !s.moreError && s.items.length < s.total) run('more')
  }, [settled, run])

  // Optional auto refresh (CartList: every 10 s), timed from the last settled request.
  const every = opts.autoRefreshMs
  useEffect(() => {
    if (!every || !settled) return undefined
    const t = setTimeout(() => run('refresh'), every)
    return () => clearTimeout(t)
  }, [settled, every, run])

  // Scroll back to where the user was, once, after the restored rows are on screen.
  useEffect(() => {
    if (scrollTo.current == null || !state.items) return
    const y = scrollTo.current
    scrollTo.current = null
    const raf = typeof requestAnimationFrame === 'function' ? requestAnimationFrame : (f) => setTimeout(f, 0)
    raf(() => { try { window.scrollTo(0, y) } catch (_) { /* old browsers */ } })
  }, [state.items])

  // The sentinel: one observer per element.
  const observer = useRef(null)
  const sentinelRef = useCallback((el) => {
    if (observer.current) { observer.current.disconnect(); observer.current = null }
    visible.current = false
    if (!el || !observing) return
    observer.current = new window.IntersectionObserver((entries) => {
      const hit = entries.some((en) => en.isIntersecting)
      visible.current = hit
      const s = stateRef.current
      if (hit && !s.moreError && !s.error) run('more')
    }, { rootMargin: '0px 0px 600px 0px' })
    observer.current.observe(el)
  }, [observing, run])
  useEffect(() => () => { if (observer.current) observer.current.disconnect() }, [])

  const loadMore = useCallback(() => {
    if (stateRef.current.moreError) {
      const cleared = { ...stateRef.current, moreError: null }
      stateRef.current = cleared
      setState(cleared)
    }
    run('more')
  }, [run])
  const reload = useCallback(() => run('refresh'), [run])
  const removeItem = useCallback((id) => {
    editSeq.current += 1
    edits.current = [...edits.current, { seq: editSeq.current, id, remove: true }]
    const s = stateRef.current
    if (!s.items || !s.items.some((it) => it.id === id)) return
    const next = { ...s, items: s.items.filter((it) => it.id !== id), total: Math.max(0, s.total - 1) }
    stateRef.current = next
    setState(next)
  }, [])
  const updateItem = useCallback((id, patch) => {
    if (patch && typeof patch === 'object') {
      editSeq.current += 1
      edits.current = [...edits.current, { seq: editSeq.current, id, patch }]
    }
    const s = stateRef.current
    const items = patchItem(s.items, id, patch)
    if (items === s.items) return
    const next = { ...s, items }
    stateRef.current = next
    setState(next)
  }, [])
  const snapshot = useCallback(() => ({
    count: stateRef.current.items ? stateRef.current.items.length : 0,
    scrollY: typeof window !== 'undefined' ? window.scrollY || 0 : 0,
  }), [])

  const items = state.items
  return {
    items, total: state.total, meta: state.meta, loading, error: state.error, moreError: state.moreError,
    hasMore: !!items && items.length < state.total, loadMore, reload, removeItem, updateItem, sentinelRef, observing, snapshot,
  }
}

function total(d) {
  return d && Number.isFinite(d.total) && d.total >= 0 ? d.total : cleanItems(d && d.items).length
}

function meta(d) {
  if (!d || typeof d !== 'object') return {}
  const { items, ...rest } = d // eslint-disable-line no-unused-vars
  return rest
}
