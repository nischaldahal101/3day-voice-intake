// node --test src/lib/vendorRows.test.mjs  (vendor documents UI chunk 1: phone rows, summaries, plain words)
import test from 'node:test'
import assert from 'node:assert/strict'
import { calendarDate, cleanMeta, mapsHref, shortDate } from './format.js'
import {
  checkGroups, customerRowPill, customerRowSummary, docNames, docRowStatus, docTitle, docsDeleteHint, flagLabel, materialListSummary, qtyMeta,
  totalsRows, unitPriceText,
} from './documents.js'
import { COMMISSION_NOTICE, TYPE_UNKNOWN, cartItemRow, estimateLine, fillModeNote, fillNoticeText, flagTexts } from './carts.js'

test('cleanMeta leaves out empty values and the old dash, keeps nodes and numbers', () => {
  const node = { type: 'span' }
  assert.deepEqual(cleanMeta([' SKU-1 ', null, '', '\u2014', false, 'Qty 2', node, 3, NaN, undefined]),
    ['SKU-1', 'Qty 2', node, '3'])
  assert.deepEqual(cleanMeta(null), [])
})

test('mapsHref encodes the address, null without one', () => {
  assert.equal(mapsHref('1 Main St, Springfield, IL'), 'https://maps.apple.com/?q=1%20Main%20St%2C%20Springfield%2C%20IL')
  assert.equal(mapsHref('  '), null)
  assert.equal(mapsHref(null), null)
})

test('qty / unit price / flag words for a row', () => {
  assert.equal(qtyMeta(2), 'Qty 2')
  assert.equal(qtyMeta(1.5), 'Qty 1.5')
  assert.equal(qtyMeta(null), null)
  assert.equal(unitPriceText(199, 2), '$199.00 each')
  assert.equal(unitPriceText(199, 1), '$199.00')
  assert.equal(unitPriceText(199, null), '$199.00')
  assert.equal(unitPriceText(null, 2), null)
  assert.equal(flagLabel('special_order'), 'Special order')
  assert.equal(flagLabel('price_as_printed'), 'Price as printed')
  assert.equal(flagLabel('No price yet'), 'No price yet')
  assert.equal(flagLabel('kept'), 'kept')            // one plain word: shown as sent
  assert.equal(flagLabel(''), null)
  assert.equal(flagLabel(3), null)
})

test('material list summary: count + exact-cent total, unpriced lines counted not guessed', () => {
  const sec = (lines) => ({ sections: [{ vendor: 'X', lines }] })
  assert.equal(materialListSummary(sec([{ unit_price: 1234.56, quantity: 1 }, { unit_price: 199, quantity: 2 },
    { unit_price: 0.1, quantity: 3 }])), '3 items \u00b7 $1,632.86')
  assert.equal(materialListSummary(sec([{ unit_price: 10, quantity: 1 }, { unit_price: null, quantity: 2 }])),
    '2 items \u00b7 $10.00 + 1 without a price')
  assert.equal(materialListSummary(sec([{ unit_price: null, quantity: 2 }])), '1 item')
  assert.equal(materialListSummary({ sections: [] }), 'No items')
  assert.equal(materialListSummary(null), 'No items')
  assert.equal(materialListSummary({ sections: [{ lines: 'x' }, null, { lines: [null, { unit_price: 5, quantity: 1 }] }] }),
    '1 item \u00b7 $5.00')
})

test('shortDate: today with the time, this year the day, else with the year (branch time)', () => {
  const now = new Date('2026-12-29T18:00:00Z') // Dec 29, 12:00 PM CST
  assert.equal(shortDate('2026-12-29T15:04:00Z', now), 'Today 9:04 AM')
  assert.equal(shortDate('2026-12-20T15:04:00Z', now), 'Dec 20')
  assert.equal(shortDate('2026-12-20T15:04:00Z', now, true), 'Dec 20, 9:04 AM')
  assert.equal(shortDate('2025-12-20T15:04:00Z', now), 'Dec 20, 2025')
  assert.equal(shortDate('2026-12-30T03:00:00Z', now), 'Today 9:00 PM') // Dec 30 UTC is still Dec 29 in the branch
  assert.equal(shortDate('bad', now), null)
  assert.equal(shortDate(null, now), null)
})

test('docTitle: vendor + type in plain words; the file name before the vendor is read (UI-17 / F-225)', () => {
  assert.equal(docTitle({ vendor: 'Onyx Collection', document_type: 'order' }), 'Onyx Collection order')
  assert.equal(docTitle({ vendor: 'Ferguson', document_type: 'quote' }), 'Ferguson quote')
  assert.equal(docTitle({ vendor: 'Ferguson', document_type: 'other' }), 'Ferguson')
  assert.equal(docTitle({ vendor: 'Ferguson', document_type: 'order_preview' }), 'Ferguson')
  assert.equal(docTitle({ vendor: null, status: 'processing', filename: ' quote 12.pdf ' }), 'quote 12.pdf')
  assert.equal(docTitle({ vendor: null, status: 'failed', filename: 'q.pdf' }), 'q.pdf')
  assert.equal(docTitle({ vendor: null, status: 'processing' }), 'New document')
  assert.equal(docTitle({ vendor: ' ', status: 'queued' }), 'New document')
  // a stuck leftover is never called new / reading
  assert.equal(docTitle({ vendor: null, status: 'processing', stuck: true }), 'Vendor document')
  assert.equal(docTitle({ vendor: null, status: 'failed' }), 'Vendor document')
  assert.equal(docTitle({ vendor: 'Onyx', document_type: 'order', filename: 'x.pdf' }), 'Onyx order')
  assert.equal(docTitle(null), 'Vendor document')
})

test('docNames (F-220): same name on the same day gets the time, then the file name', () => {
  const now = new Date('2026-12-29T18:00:00Z')
  const o = { vendor: 'Onyx Collection', document_type: 'order', status: 'done' }
  const names = docNames([
    { ...o, id: 'a', created_at: '2026-12-20T15:04:00Z', filename: 'a.pdf' },
    { ...o, id: 'b', created_at: '2026-12-20T17:30:00Z', filename: 'b.pdf' },
    { ...o, id: 'c', created_at: '2026-12-20T17:30:10Z', filename: 'c.pdf' },
    { ...o, id: 'd', created_at: '2026-12-18T15:04:00Z', filename: 'd.pdf' },
    { vendor: 'Ferguson', document_type: 'quote', id: 'e', created_at: '2026-12-20T15:04:00Z', filename: 'e.pdf' },
    { id: 'f', vendor: null, status: 'processing', created_at: '2026-12-29T15:00:00Z', filename: 'f.pdf' },
    null, { id: 3 },
  ], now)
  assert.equal(names.size, 6)
  assert.deepEqual(names.get('a'), { title: 'Onyx Collection order', when: 'Dec 20, 9:04 AM', file: null, name: 'Onyx Collection order \u00b7 Dec 20, 9:04 AM' })
  assert.equal(names.get('b').name, 'Onyx Collection order \u00b7 Dec 20, 11:30 AM (b.pdf)')
  assert.equal(names.get('c').name, 'Onyx Collection order \u00b7 Dec 20, 11:30 AM (c.pdf)')
  assert.equal(names.get('d').name, 'Onyx Collection order \u00b7 Dec 18')
  assert.equal(names.get('e').name, 'Ferguson quote \u00b7 Dec 20')
  assert.equal(names.get('f').name, 'f.pdf \u00b7 Today 9:00 AM')
  // two unread documents with the same file name on the same day: the time, never the file twice
  const un = docNames([
    { id: 'p', vendor: null, status: 'failed', created_at: '2026-12-20T15:04:00Z', filename: 'q.pdf' },
    { id: 'q', vendor: null, status: 'failed', created_at: '2026-12-20T15:04:00Z', filename: 'q.pdf' },
  ], now)
  assert.equal(un.get('p').name, 'q.pdf \u00b7 Dec 20, 9:04 AM')
  assert.equal(un.get('p').file, null)
  // no date at all: the file name tells them apart
  const nd = docNames([{ ...o, id: 'x', filename: 'x.pdf' }, { ...o, id: 'y', filename: 'y.pdf' }], now)
  assert.equal(nd.get('x').name, 'Onyx Collection order (x.pdf)')
  assert.equal(docNames(null).size, 0)
})

test('customers list row: summary line and ONE pill, most urgent first', () => {
  const now = new Date('2026-12-29T18:00:00Z')
  assert.equal(customerRowSummary({ document_count: 3, last_upload_at: '2026-12-20T15:04:00Z' }, now), '3 documents \u00b7 Dec 20')
  assert.equal(customerRowSummary({ document_count: 1, last_upload_at: null }, now), '1 document')
  assert.equal(customerRowSummary(null, now), '')
  const all = { fieldpulse_status: 'attention', warn_count: 2, processing_count: 1 }
  assert.equal(customerRowPill(all).text, 'Needs attention')
  assert.equal(customerRowPill({ ...all, fieldpulse_status: 'sent' }).text, '2 warnings')
  assert.equal(customerRowPill({ warn_count: 1 }).text, '1 warning')
  assert.equal(customerRowPill({ processing_count: 1, fieldpulse_status: 'sent' }).text, 'Reading\u2026')
  assert.equal(customerRowPill({ processing_count: 2 }).text, '2 reading\u2026')
  assert.deepEqual(customerRowPill({ fieldpulse_status: 'dry_run' }), { text: 'Dry run', className: 'pill fp-list fp-list-dry_run' })
  assert.deepEqual(customerRowPill({ fieldpulse_status: 'weird' }), { text: 'Not sent', className: 'pill fp-list fp-list-not_sent' })
  assert.equal(customerRowPill(null).text, 'Not sent')
})

test('checkGroups: warnings first, then notes; passed checks only counted', () => {
  const g = checkGroups([{ level: 'ok', message: 'Adds up.' }, { level: 'info', message: 'Tax note.' },
    { level: 'warn', code: 'job_name_mismatch' }, null, { level: 'ok', message: 'Two.' }])
  assert.deepEqual(g.shown, [{ level: 'warn', text: 'job_name_mismatch' }, { level: 'info', text: 'Tax note.' }])
  assert.deepEqual(g.passed, ['Adds up.', 'Two.'])
  assert.deepEqual(checkGroups('x'), { shown: [], passed: [] })
})

test('totalsRows: only printed values, Total last and bold', () => {
  assert.deepEqual(totalsRows({ subtotal: 1302.56, tax: 107.46, freight: null, total: 1410.02 }), [
    { label: 'Subtotal', value: '$1,302.56', strong: false },
    { label: 'Tax', value: '$107.46', strong: false },
    { label: 'Total', value: '$1,410.02', strong: true },
  ])
  assert.deepEqual(totalsRows({ tax: '5' }), [])
  assert.deepEqual(totalsRows(null), [])
})

test('cartItemRow: brand + total, model / qty / each / finish / type in the muted line', () => {
  const ai = { source: 'ai' }
  // UI-16: brand + model is the title (the model is no longer repeated in the grey line)
  assert.deepEqual(cartItemRow({ brand: 'Kohler', model: 'K-1', finish: 'Chrome', quantity: 2, unit_price: '199.00', item_type: 'Faucet' }, ai), {
    title: 'Kohler K-1', amount: '$398.00', meta: ['Qty 2', '$199.00 each', 'Chrome', 'Looks like: Faucet'], flag: null,
  })
  assert.deepEqual(cartItemRow({ brand: 'Moen', model: 'T2903', quantity: 1, unit_price: '310.20', item_type: null }, ai), {
    title: 'Moen T2903', amount: '$310.20', meta: ['Qty 1'], flag: TYPE_UNKNOWN,
  })
  assert.equal(cartItemRow({ brand: 'Kohler', quantity: 1, unit_price: '1' }, null).title, 'Kohler')
  // F-224: no readable quantity -> the unit price says "each" (it is not the line total)
  assert.equal(cartItemRow({ brand: 'Moen', model: 'T1', quantity: null, unit_price: '42.50' }, null).amount, '$42.50 each')
  // types not decided yet: no flag, no guess; no brand: the model is the title; no price: null
  assert.deepEqual(cartItemRow({ model: 'X9', quantity: null, unit_price: null }, null), { title: 'X9', amount: null, meta: [], flag: null })
  assert.deepEqual(cartItemRow({ unit_price: '5' }, null), { title: 'Item', amount: '$5.00 each', meta: [], flag: null })
  assert.equal(cartItemRow(null, null).title, 'Item')
})

test('Fill card plain words: estimate subtitle, mode, commission notice, short flags', () => {
  assert.equal(estimateLine({ title: 'Master Bath Remodel Estimate', status: 'Accepted', total: 24850.5 }),
    'Master Bath Remodel Estimate \u00b7 Accepted \u00b7 $24,850.50')
  assert.equal(estimateLine({ id: 7 }), 'Estimate 7')
  assert.equal(estimateLine(null), null)
  assert.equal(fillModeNote('test_customer_only'), 'Test mode: only the test customer is changed.')
  assert.equal(fillModeNote('dry_run'), 'Dry run: nothing is sent.')
  assert.equal(fillModeNote('live'), null)
  assert.equal(fillModeNote(null), null)
  assert.equal(fillNoticeText(COMMISSION_NOTICE), 'FieldPulse will set the commission recipient on save.')
  assert.equal(fillNoticeText('Something else.'), 'Something else.')
  assert.equal(fillNoticeText(''), null)
  // kept_text is shortened, never removed (safety text).
  assert.deepEqual(flagTexts(['kept_text']), ['Your text kept; ours added below'])
})

test('UI-15: "Preview ready" opening cut from the preview message, rest kept', async () => {
  const { fillMessageText } = await import('./carts.js')
  assert.equal(fillMessageText('Preview ready: 1 product needs you to pick its line (skipped if you don\u2019t). Nothing is changed until you press Apply.'),
    '1 product needs you to pick its line (skipped if you don\u2019t). Nothing is changed until you press Apply.')
  assert.equal(fillMessageText('Preview ready. 2 lines to fill.'), '2 lines to fill.')
  assert.equal(fillMessageText('Needs attention: the estimate was restored.'), 'Needs attention: the estimate was restored.')
  assert.equal(fillMessageText('Preview ready'), 'Preview ready')
  assert.equal(fillMessageText(''), null)
  assert.equal(fillMessageText(null), null)
})

test('F-225 / UI-17: document row status pill and the delete hint never promise an impossible swipe', () => {
  assert.equal(docRowStatus({ status: 'done' }), null)
  assert.deepEqual(docRowStatus({ status: 'processing' }), { text: 'Reading\u2026', className: 'pill job-status status-processing' })
  assert.deepEqual(docRowStatus({ status: 'queued' }), { text: 'Waiting', className: 'pill job-status status-queued' })
  assert.deepEqual(docRowStatus({ status: 'processing', stuck: true }), { text: 'Stuck', className: 'pill job-status status-failed' })
  assert.deepEqual(docRowStatus({ status: 'failed' }), { text: 'Failed', className: 'pill job-status status-failed' })
  const done = { status: 'done' }
  const reading = { status: 'processing' }
  assert.equal(docsDeleteHint([done, { status: 'failed' }], true), 'To delete one, swipe it left or open it.')
  assert.equal(docsDeleteHint([done, { status: 'processing', stuck: true }], null), 'To delete one, swipe it left or open it.')
  assert.equal(docsDeleteHint([done, reading], true),
    'To delete one, swipe it left or open it. A document being read can\u2019t be deleted yet.')
  assert.equal(docsDeleteHint([reading], true), 'A document being read can\u2019t be deleted yet.')
  assert.equal(docsDeleteHint([{ status: 'done', can_delete: false }], true), 'A document being read can\u2019t be deleted yet.')
  assert.equal(docsDeleteHint([done], false), null)
  assert.equal(docsDeleteHint([], true), null)
})

test('UI-19: calendarDate formats a plain YYYY-MM-DD day, anything else as printed', () => {
  assert.equal(calendarDate('2026-12-01'), 'Dec 1, 2026')
  assert.equal(calendarDate(' 2025-01-31 '), 'Jan 31, 2025')
  assert.equal(calendarDate('2024-02-29'), 'Feb 29, 2024')
  assert.equal(calendarDate('2025-02-29'), '2025-02-29')
  assert.equal(calendarDate('2026-13-01'), '2026-13-01')
  assert.equal(calendarDate('12/01/2026'), '12/01/2026')
  assert.equal(calendarDate('2026-12-01T10:00:00Z'), '2026-12-01T10:00:00Z')
  assert.equal(calendarDate(''), null)
  assert.equal(calendarDate(null), null)
})
