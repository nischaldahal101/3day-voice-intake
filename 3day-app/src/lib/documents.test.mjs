// node --test src/lib/documents.test.mjs  (pure helpers; no DOM, no network)
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  canDeleteDocument, customerPageNeedsRefresh, customerRowNeedsRefresh, deleteDocumentPrompt, listStatusLabel,
  parseDocumentsHash,
} from './documents.js'

test('F-80: refresh continues after reading ends while the list sync is pending or sending', () => {
  // Reading -> read done, sync queued (server says sync_pending) -> sending -> sent.
  const page = (over) => ({ processing_count: 0, sync_pending: false, fieldpulse: { status: 'not_sent' }, ...over })
  assert.equal(customerPageNeedsRefresh(page({ processing_count: 1 })), true)
  assert.equal(customerPageNeedsRefresh(page({ sync_pending: true })), true)
  assert.equal(customerPageNeedsRefresh(page({ fieldpulse: { status: 'sending' } })), true)
  assert.equal(customerPageNeedsRefresh(page({ fieldpulse: { status: 'sent' } })), false)
  assert.equal(customerPageNeedsRefresh(page({ fieldpulse: { status: 'attention' } })), false)
  assert.equal(customerPageNeedsRefresh(null), false)
  assert.equal(customerPageNeedsRefresh({ fieldpulse: null }), false)
  const row = (over) => ({ processing_count: 0, sync_pending: false, fieldpulse_status: 'not_sent', ...over })
  assert.equal(customerRowNeedsRefresh(row({ processing_count: 2 })), true)
  assert.equal(customerRowNeedsRefresh(row({ sync_pending: true })), true)
  assert.equal(customerRowNeedsRefresh(row({ fieldpulse_status: 'sending' })), true)
  assert.equal(customerRowNeedsRefresh(row({ fieldpulse_status: 'dry_run' })), false)
  assert.equal(customerRowNeedsRefresh(row({ sync_pending: 'yes' })), false)
})

test('labels and hashes', () => {
  assert.equal(listStatusLabel('held'), 'Held (dry run)')
  assert.equal(listStatusLabel('bogus'), 'Not sent')
  assert.deepEqual(parseDocumentsHash('#documents/c/18809123'), { view: 'customer', customerId: '18809123' })
})

test('F-85: canDeleteDocument matches the server rule (not while being read, unless stuck)', () => {
  // Compact customer-page rows have no can_delete: status + stuck decide (documents_panel._can_delete).
  assert.equal(canDeleteDocument({ status: 'done' }), true)
  assert.equal(canDeleteDocument({ status: 'failed' }), true)
  assert.equal(canDeleteDocument({ status: 'queued' }), false)
  assert.equal(canDeleteDocument({ status: 'processing', stuck: false }), false)
  assert.equal(canDeleteDocument({ status: 'queued', stuck: true }), true)
  assert.equal(canDeleteDocument({ status: 'processing', stuck: true }), true)
  assert.equal(canDeleteDocument({ status: 'processing', stuck: 'yes' }), false)
  // The detail screen's server-computed can_delete wins.
  assert.equal(canDeleteDocument({ status: 'done', can_delete: false }), false)
  assert.equal(canDeleteDocument({ status: 'processing', can_delete: true }), true)
  assert.equal(canDeleteDocument(null), false)
  assert.equal(canDeleteDocument('doc_1'), false)
})

test('F-85: deleteDocumentPrompt is the shared confirm text', () => {
  const t = deleteDocumentPrompt('quote.pdf', 'Jane Doe')
  assert.match(t, /^Delete this vendor document\?/)
  assert.match(t, /File: quote\.pdf\n/)
  assert.match(t, /Customer: Jane Doe\n/)
  assert.match(t, /It cannot be undone\.$/)
  const blank = deleteDocumentPrompt(null, '  ')
  assert.match(blank, /File: unknown\n/)
  assert.match(blank, /Customer: none\n/)
})

test('O1: onyxOrderView (kits as one row, parts included, add-ons, price notes)', async () => {
  const { onyxOrderView, costText, kitSummary, NO_COST } = await import('./documents.js')
  assert.equal(onyxOrderView({ vendor: 'Ferguson', lines: [] }), null)
  assert.equal(onyxOrderView(null), null)
  assert.equal(onyxOrderView({ onyx: [] }), null)
  const v = onyxOrderView({ onyx: {
    reference: '1234567', job_name: 'Testerson', po: '00099', price_kind: 'cost',
    order_total_cost: '1211.61',
    kits: [{ title: 'Standard Shower Kit', kit_id: '#7000001', cost: '1111.11', type_guess: 'Shower Base',
      base: { size: '60" x 32"', color: 'White', finish: 'Gloss Smooth', curb: 'Low Profile', drain: 'Center' },
      walls: { height: '84"', color: 'White', style: 'Wavy Tile' },
      parts: [{ title: 'Shower Base', item: '#5000001' }, { title: null, item: '#5000002' }, 'junk'] }],
    items: [
      { title: 'Corner Seat', color: 'White', finish: 'Gloss Smooth', quantity: null, cost: '50.50', unit_cost: '50.50', type_guess: 'Corner Seat' },
      { title: 'Flat Trim', quantity: 2, cost: '60.00', unit_cost: null, type_guess: null },
    ] } })
  assert.equal(v.jobName, 'Testerson')
  assert.equal(v.reference, '1234567')
  assert.equal(v.priceNote.level, 'ok')
  assert.equal(v.kits.length, 1)
  assert.equal(v.kits[0].cost, '$1,111.11')
  assert.deepEqual(v.kits[0].parts, ['Shower Base', '#5000002'])
  assert.equal(v.kits[0].summary,
    'Base: 60" x 32", White, Gloss Smooth, curb Low Profile, Center drain. Walls: 84", White, Wavy Tile.')
  assert.equal(v.kits[0].type, 'Looks like: Shower Base')
  assert.equal(v.items[0].colorFinish, 'White Gloss Smooth')
  assert.equal(v.items[0].qty, '—')
  assert.equal(v.items[0].type, 'Looks like: Corner Seat')
  assert.equal(v.items[1].type, 'Type not identified')
  assert.equal(v.items[1].perPieceUnclear, true)
  assert.equal(v.items[0].perPieceUnclear, false)
  assert.equal(v.totalCost, '$1,211.61')
  // List / none / bogus price kinds; no cost reads as a plain note.
  const list = onyxOrderView({ onyx: { price_kind: 'list', kits: [{ cost: null }], items: [] } })
  assert.match(list.priceNote.text, /list prices, not your cost/)
  assert.equal(list.kits[0].cost, NO_COST)
  assert.equal(list.kits[0].title, 'Kit')
  assert.equal(onyxOrderView({ onyx: { price_kind: 'weird' } }).priceKind, 'unclear')
  assert.equal(onyxOrderView({ onyx: { price_kind: 'none' } }).totalCost, NO_COST)
  assert.equal(costText('12'), '$12.00')
  assert.equal(costText(12.5), NO_COST)
  assert.equal(costText('-1'), NO_COST)
  assert.equal(kitSummary({}), 'Base and walls not read.')
  assert.deepEqual(v.linesAsRead, [])
  // F-139: unstructured Onyx read -> raw lines only as evidence.
  const raw = onyxOrderView({ lines: [], onyx: { price_kind: 'none', kits: [], items: [],
    lines_as_read: [{ name: 'Shower Kit', unit_price: 2000 }, null] } })
  assert.equal(raw.linesAsRead.length, 1)
})
