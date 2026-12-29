// node --test src/lib/vendorRows.test.mjs  (vendor documents UI chunk 1: phone rows, summaries, plain words)
import test from 'node:test'
import assert from 'node:assert/strict'
import { cleanMeta, mapsHref } from './format.js'
import { flagLabel, materialListSummary, qtyMeta, shortDocName, unitPriceText } from './documents.js'
import { COMMISSION_NOTICE, estimateLine, fillModeNote, fillNoticeText, flagTexts } from './carts.js'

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

test('shortDocName: vendor + type + day, else the file name (cut by CSS)', () => {
  const now = new Date('2026-12-29T12:00:00')
  const doc = { vendor: 'Onyx Collection', document_type: 'order', created_at: '2026-12-20T15:04:00' }
  assert.deepEqual(shortDocName(doc, 'long.pdf', now), { text: 'Onyx Collection order \u00b7 Dec 20', truncate: false })
  assert.deepEqual(shortDocName({ ...doc, created_at: '2025-12-20T15:04:00' }, null, now),
    { text: 'Onyx Collection order \u00b7 Dec 20, 2025', truncate: false })
  assert.deepEqual(shortDocName({ ...doc, document_type: null }, null, now), { text: 'Onyx Collection \u00b7 Dec 20', truncate: false })
  assert.deepEqual(shortDocName(null, 'Onyx_Order_Preview_final_v2.pdf', now), { text: 'Onyx_Order_Preview_final_v2.pdf', truncate: true })
  assert.deepEqual(shortDocName({ vendor: 'Onyx', created_at: 'bad' }, 'a.pdf', now), { text: 'a.pdf', truncate: true })
  assert.deepEqual(shortDocName(null, null, now), { text: 'a document', truncate: false })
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
