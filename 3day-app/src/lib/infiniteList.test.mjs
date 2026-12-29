// node --test src/lib/infiniteList.test.mjs  (pure helpers of lib/useInfiniteList.js)
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  MAX_LIMIT, PAGE_SIZE, appendPage, cleanItems, groupByDate, mergeRefresh, refreshLimit, sectionLabel,
} from './infiniteList.js'

const r = (...ids) => ids.map((id) => ({ id }))
const ids = (list) => list.map((it) => it.id)

test('constants', () => {
  assert.equal(PAGE_SIZE, 50)
  assert.equal(MAX_LIMIT, 100)
})

test('cleanItems keeps only objects with a string id', () => {
  assert.deepEqual(ids(cleanItems([{ id: 'a' }, null, 3, { id: 7 }, { id: '' }, { id: 'b' }])), ['a', 'b'])
  assert.deepEqual(cleanItems(undefined), [])
})

test('appendPage appends in server order and drops duplicates (shifted rows, repeats in the page)', () => {
  assert.deepEqual(ids(appendPage(r('a', 'b', 'c'), r('c', 'd', 'd', 'e'))), ['a', 'b', 'c', 'd', 'e'])
  assert.deepEqual(ids(appendPage(null, r('x'))), ['x'])
  // the shown copy wins (a page never rewrites a row already on screen)
  const out = appendPage([{ id: 'a', v: 1 }], [{ id: 'a', v: 2 }])
  assert.equal(out[0].v, 1)
})

test('refreshLimit: rows shown, at least 50, at most 100', () => {
  assert.equal(refreshLimit(0), 50)
  assert.equal(refreshLimit(4), 50)
  assert.equal(refreshLimit(73), 73)
  assert.equal(refreshLimit(100), 100)
  assert.equal(refreshLimit(250), 100)
  assert.equal(refreshLimit(NaN), 50)
})

test('mergeRefresh: end reached -> the fresh list is the whole list (deleted rows go, new rows on top)', () => {
  const out = mergeRefresh(r('a', 'b', 'c', 'd'), r('n', 'a', 'c', 'd'), { limit: 50, total: 4 })
  assert.deepEqual(ids(out), ['n', 'a', 'c', 'd'])
  const fresh = [{ id: 'a', v: 2 }]
  assert.equal(mergeRefresh([{ id: 'a', v: 1 }], fresh, { limit: 50, total: 1 })[0].v, 2)
  assert.deepEqual(mergeRefresh(r('a'), [], { limit: 50, total: 0 }), [])
})

test('mergeRefresh: more than 100 loaded -> first 100 refreshed, the rest kept', () => {
  const shown = Array.from({ length: 150 }, (_, i) => ({ id: `r${i}` }))
  // r3 was deleted, two new rows arrived: the fresh first 100 = n1, n2, r0..r99 minus r3 (= 101 rows -> 100)
  const fresh = [{ id: 'n1' }, { id: 'n2' }, ...shown.slice(0, 99).filter((x) => x.id !== 'r3')]
  assert.equal(fresh.length, 100)
  const out = mergeRefresh(shown, fresh, { limit: 100, total: 151 })
  assert.equal(out.length, 151)
  assert.deepEqual(ids(out).slice(0, 3), ['n1', 'n2', 'r0'])
  assert.ok(!ids(out).includes('r3'))
  assert.deepEqual(ids(out).slice(-2), ['r148', 'r149'])
  assert.equal(new Set(ids(out)).size, out.length)
})

test('mergeRefresh: rows pushed out of the window by new rows stay (no row lost at the bottom)', () => {
  const shown = Array.from({ length: 50 }, (_, i) => ({ id: `r${i}` }))
  const fresh = [{ id: 'n1' }, { id: 'n2' }, ...shown.slice(0, 48)]
  const out = mergeRefresh(shown, fresh, { limit: 50, total: 60 })
  assert.deepEqual(ids(out).slice(-3), ['r47', 'r48', 'r49'])
  assert.equal(out.length, 52)
})

// Local-time dates: the Date(y, m, d, ...) constructor is the device's zone, so these hold in any TZ.
const iso = (...a) => new Date(...a).toISOString()
const NOW = new Date(2026, 11, 29, 10, 30) // 29 Dec 2026, 10:30 local

test('sectionLabel: boundaries at local midnight', () => {
  assert.equal(sectionLabel(iso(2026, 11, 29, 0, 0, 0), NOW), 'Today')
  assert.equal(sectionLabel(iso(2026, 11, 29, 23, 59), NOW), 'Today')
  assert.equal(sectionLabel(iso(2026, 11, 30, 1, 0), NOW), 'Today') // clock ahead
  assert.equal(sectionLabel(iso(2026, 11, 28, 23, 59, 59), NOW), 'Yesterday')
  assert.equal(sectionLabel(iso(2026, 11, 28, 0, 0, 0), NOW), 'Yesterday')
  assert.equal(sectionLabel(iso(2026, 11, 27, 23, 59, 59), NOW), 'December 2026')
  assert.equal(sectionLabel(iso(2026, 10, 30, 23, 0), NOW), 'November 2026')
  assert.equal(sectionLabel(iso(2025, 11, 31, 12, 0), NOW), 'December 2025')
})

test('sectionLabel: month and year change for Yesterday', () => {
  const jan1 = new Date(2027, 0, 1, 8, 0)
  assert.equal(sectionLabel(iso(2026, 11, 31, 22, 0), jan1), 'Yesterday')
  assert.equal(sectionLabel(iso(2026, 11, 30, 22, 0), jan1), 'December 2026')
  const mar1 = new Date(2026, 2, 1, 0, 5)
  assert.equal(sectionLabel(iso(2026, 1, 28, 12, 0), mar1), 'Yesterday')
  assert.equal(sectionLabel(iso(2026, 1, 27, 12, 0), mar1), 'February 2026')
})

test('sectionLabel: missing / unreadable date', () => {
  assert.equal(sectionLabel(null, NOW), 'Date unknown')
  assert.equal(sectionLabel('', NOW), 'Date unknown')
  assert.equal(sectionLabel('not a date', NOW), 'Date unknown')
})

test('groupByDate: consecutive runs, order kept, unique keys', () => {
  const items = [
    { id: 'a', at: iso(2026, 11, 29, 9) },
    { id: 'b', at: iso(2026, 11, 29, 1) },
    { id: 'c', at: iso(2026, 11, 28, 20) },
    { id: 'd', at: iso(2026, 11, 3) },
    { id: 'e', at: iso(2026, 10, 20) },
    { id: 'f', at: null },
  ]
  const secs = groupByDate(items, (it) => it.at, NOW)
  assert.deepEqual(secs.map((s) => s.label), ['Today', 'Yesterday', 'December 2026', 'November 2026', 'Date unknown'])
  assert.deepEqual(secs.map((s) => ids(s.items)), [['a', 'b'], ['c'], ['d'], ['e'], ['f']])
  assert.equal(new Set(secs.map((s) => s.key)).size, secs.length)
  assert.deepEqual(groupByDate([], (it) => it.at, NOW), [])
})
