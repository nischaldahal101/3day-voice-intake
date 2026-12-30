// node --test src/lib/carts.test.mjs  (pure helpers; no DOM, no network). Made-up data.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  FP_STATE_LABEL, cartBadge, cartMoney, cartStatusLabel, fpStateLabel, matchPending, matchText, count, deleteCartPrompt, expiryText, groupByRoom, itemTitle, itemTypeView, TYPE_UNKNOWN,
  lineTotal, parseCartsHash, qtyText, safeLink, toCents,
  FILL_STATE_LABEL, fillStateLabel, fillBusy, flagTexts, costChangeText, estimateLabel, productLabel, lineLabel,
  applyPrompt, undoPrompt, fixByHandText,
  FILL_WAIT_MAX_ERRORS, FILL_WAIT_MAX_POLLS, autoFillExpected, autoFillWait, fillWait, fillWaitStep,
  shouldWaitForFill, waitKey, typeGuessText, lineOptions, compareRows, addedBelow, fillPlanWritten,
} from './carts.js'

test('hashes', () => {
  assert.deepEqual(parseCartsHash('#carts'), { view: 'list' })
  assert.deepEqual(parseCartsHash('#carts/'), { view: 'list' })
  assert.deepEqual(parseCartsHash('#carts/cart_0123456789ab'), { view: 'detail', cartId: 'cart_0123456789ab' })
  for (const bad of ['#carts/Pat Example', '#carts/cart_XYZ', '#cartsx', '#documents', '', null, '#carts/cart_0123456789ab/x']) {
    assert.equal(parseCartsHash(bad), null, String(bad))
  }
})

test('money is exact from decimal strings', () => {
  assert.equal(toCents('1502.76'), 150276)
  assert.equal(toCents('46.67'), 4667)
  assert.equal(toCents('12'), 1200)
  assert.equal(toCents('12.5'), 1250)
  for (const bad of [null, 12.5, '', '-1.00', '1e3', '$12', '1,000.00', 'abc']) assert.equal(toCents(bad), null)
  assert.equal(cartMoney('1502.76'), '$1,502.76')
  assert.equal(cartMoney(null), '—')
  assert.equal(lineTotal(2, '46.67'), '$93.34')
  assert.equal(lineTotal(3, '0.10'), '$0.30') // no float drift
  assert.equal(lineTotal(null, '46.67'), '—')
  assert.equal(lineTotal(2, null), '—')
  assert.equal(lineTotal(1.5, '1.00'), '—')
  assert.equal(qtyText(2), '2')
  assert.equal(qtyText('2'), '—')
})

test('grouping, titles, links, labels', () => {
  const g = groupByRoom([
    { room: 'bathroom', brand: 'Testbrand', model: 'TB-1' },
    { room: 'Kitchen', model: 'OB-2' },
    { room: ' bathroom ', brand: 'Testbrand', model: 'TB-3' },
    { room: null, model: 'X' },
    null, 'junk', [],
  ])
  assert.deepEqual(g.map((x) => [x.room, x.items.length]), [['bathroom', 2], ['Kitchen', 1], ['Other', 1]])
  assert.deepEqual(groupByRoom(null), [])
  assert.equal(itemTitle({ brand: 'Testbrand', model: 'TB-1' }), 'Testbrand TB-1')
  assert.equal(itemTitle({ model: 'TB-1' }), 'TB-1')
  assert.equal(itemTitle({}), '—')
  assert.equal(safeLink('https://www.fergusonhome.com/x/p1'), 'https://www.fergusonhome.com/x/p1')
  for (const bad of ['javascript:alert(1)', 'http://x.invalid/', 'data:text/html,hi', '', null, 'nope']) {
    assert.equal(safeLink(bad), null, String(bad))
  }
  assert.equal(cartStatusLabel('needs_customer'), 'Needs customer')
  assert.equal(cartStatusLabel('bogus'), 'Unknown')
  assert.equal(count(3), 3)
  assert.equal(count(-1), null)
  assert.equal(count('3'), null)
  assert.equal(expiryText('2026-12-10'), '12/10/2026')
  assert.equal(expiryText(null), '—')
  assert.match(deleteCartPrompt('Testproject'), /^Delete the cart "Testproject"\?/)
  assert.match(deleteCartPrompt(null), /"unknown"/)
})

test('E3: badge, match text, pending', () => {
  assert.equal(cartBadge('needs_customer', null), 'Needs customer')
  assert.equal(cartBadge('linked', '  Pat Example '), 'Linked: Pat Example')
  assert.equal(cartBadge('linked', ''), 'Linked')
  assert.equal(cartBadge('linked', 7), 'Linked')
  assert.equal(cartBadge('needs_customer', 'Pat Example'), 'Needs customer')
  assert.equal(cartBadge('sent', 'Pat'), 'Linked: Pat')   // E4: a sent cart stays linked
  assert.equal(matchText({ status: 'needs_customer', match_state: 'pending' }),
    'Looking for a matching FieldPulse customer…')
  assert.equal(matchText({ status: 'needs_customer', match_state: 'done', match_reason: '2 customers match.' }),
    '2 customers match.')
  assert.equal(matchText({ status: 'needs_customer' }), 'Not matched yet.')
  assert.equal(matchText({ status: 'linked', match_reason: 7 }), null)
  assert.equal(matchText(null), null)
  assert.equal(matchPending({ status: 'needs_customer', match_state: 'pending' }), true)
  assert.equal(matchPending({ status: 'linked', match_state: 'pending' }), false)
  assert.equal(matchPending({ status: 'needs_customer', match_state: 'error' }), false)
  assert.equal(matchPending(null), false)
})

test('E4 (history) labels and E6 fill labels, busy, texts, prompts', () => {
  assert.equal(fpStateLabel('sent'), 'Sent')
  assert.equal(fpStateLabel('bogus'), 'Not sent')
  for (const k of ['not_sent', 'dry_run', 'sent', 'attention']) assert.ok(FP_STATE_LABEL[k])
  assert.equal(cartBadge('sent', 'Pat Example'), 'Linked: Pat Example')
  assert.equal(cartStatusLabel('sent'), 'Sent')
  assert.equal(fillStateLabel('preview'), 'Preview ready')
  assert.equal(fillStateLabel('applied'), 'Applied')
  assert.equal(fillStateLabel('attention'), 'Needs attention')
  assert.equal(fillStateLabel('bogus'), 'Not filled')
  for (const k of ['not_filled', 'working', 'preview', 'applied', 'attention']) assert.ok(FILL_STATE_LABEL[k])
  assert.equal(fillBusy({ busy: true }), true)
  assert.equal(fillBusy({ state: 'working' }), true)
  assert.equal(fillBusy({ state: 'preview', busy: false }), false)
  assert.equal(fillBusy(null), false)
  assert.deepEqual(flagTexts(['no_price', 'odd', 3]), ['No price, so your cost is unchanged', 'odd'])
  assert.equal(costChangeText('300.00', '412.50', true), '$300.00 → $412.50')
  assert.equal(costChangeText('300.00', '300.00', false), '$300.00')
  assert.equal(costChangeText(null, null, false), '—')
  const est = { id: 23800001, title: 'Bathroom Estimate Template 2026_02_10', status: 'Accepted', total: '18500.00' }
  assert.equal(estimateLabel(est), 'Bathroom Estimate Template 2026_02_10 (Accepted, $18,500.00)')
  assert.equal(estimateLabel({ id: 5 }), 'Estimate 5')
  assert.equal(estimateLabel(null), '—')
  assert.equal(productLabel({ name: 'Testbrand TB-100', room: 'Master Bath' }), 'Testbrand TB-100 (Master Bath)')
  assert.equal(lineLabel({ title: 'Faucet - Bathroom', line_title: 'Mechanicals' }), 'Faucet - Bathroom (Mechanicals)')
  const a = applyPrompt(est, 2)
  assert.ok(a.includes('2 line(s)') && a.includes('customer price') && a.includes('Undo'))
  // F-123: Undo names the estimate the change was MADE on (applied), not the current preview.
  const u = undoPrompt({ estimate_id: 901, estimate: { ...est, id: 901, title: 'Old estimate' }, customer_name: 'Pat Doe' })
  assert.ok(u.includes('changed it since (status, lines, prices or text)') && u.includes('Old estimate') && u.includes('Customer: Pat Doe'))
  assert.ok(undoPrompt({ estimate_id: 901 }).includes('Estimate 901'))
  assert.ok(undoPrompt(null).includes('Estimate: —'))
})

test('item type view: not decided / typed / flagged', () => {
  assert.deepEqual(itemTypeView({ item_type: 'Faucet' }, null), { text: '—', flag: false })
  const info = { source: 'ai', at: '2026-11-12T00:00:00Z' }
  assert.deepEqual(itemTypeView({ item_type: 'Faucet' }, info), { text: 'Faucet', flag: false })
  for (const it of [{ item_type: null }, { item_type: '  ' }, { item_type: 3 }, {}, null]) {
    assert.deepEqual(itemTypeView(it, info), { text: TYPE_UNKNOWN, flag: true })
  }
  assert.deepEqual(itemTypeView({ item_type: null }, { source: 'unavailable' }), { text: TYPE_UNKNOWN, flag: true })
})

test('F-110: a link / queued / working / not-yet-recorded linked cart waits for the worker', () => {
  const linkedNoRecord = { status: 'linked', fill: { state: 'not_filled', raw_state: null, updated_at: null, problem: null } }
  assert.equal(autoFillExpected(linkedNoRecord), true)
  assert.equal(autoFillExpected({ status: 'linked' }), true)
  assert.equal(autoFillExpected({ ...linkedNoRecord, status: 'needs_customer' }), false)
  assert.equal(autoFillExpected({ ...linkedNoRecord, fill: { ...linkedNoRecord.fill, problem: 'x' } }), false)
  assert.equal(autoFillExpected({ status: 'linked', fill: { state: 'preview', raw_state: 'preview', updated_at: 't1' } }), false)
  assert.equal(shouldWaitForFill({ status: 'linked', fill: { state: 'working', busy: true, updated_at: 't1' } }), true)
  assert.equal(shouldWaitForFill({ status: 'linked', fill: { state: 'applied', updated_at: 't1' } }), false)
  assert.equal(shouldWaitForFill(null), false)

  const w = autoFillWait(linkedNoRecord, null)
  assert.deepEqual(w, { since: null, polls: 0, errors: 0, auto: true, key: 'not_filled|null' })
  assert.equal(autoFillWait(linkedNoRecord, w.key), null)
  const working = { status: 'linked', fill: { state: 'working', busy: true, updated_at: 't1' } }
  assert.equal(autoFillWait(working, w.key).since, 't1')

  // link -> working -> preview, no manual refresh
  let s = fillWaitStep(w, { fill: { state: 'working', busy: true, updated_at: null } })
  assert.deepEqual(s, { done: false, polls: 1, errors: 0, note: null })
  s = fillWaitStep({ ...w, polls: s.polls }, { fill: { state: 'preview', busy: false, updated_at: 't3' } })
  assert.deepEqual(s, { done: true, polls: 2, errors: 0, note: null })
  // a changed record that is still busy (pending re-check) keeps waiting
  assert.equal(fillWaitStep(w, { fill: { state: 'working', busy: true, updated_at: 't3' } }).done, false)
  assert.equal(fillWaitStep(w, { fill: { state: 'attention', updated_at: 't3' } }).note,
    'Finished with a problem (see above).')
  const stuck = { fill: { state: 'not_filled', updated_at: null } }
  assert.deepEqual(fillWaitStep({ ...w, polls: FILL_WAIT_MAX_POLLS - 1 }, stuck), { done: true, polls: FILL_WAIT_MAX_POLLS, errors: 0, note: null })
  const m = fillWait({ fill: { updated_at: 't0' } })
  assert.deepEqual(m, { since: 't0', polls: 0, errors: 0, auto: false, key: 'undefined|t0' })
  assert.match(fillWaitStep({ ...m, polls: FILL_WAIT_MAX_POLLS - 1 }, { fill: { updated_at: 't0' } }).note, /Still waiting/)
  // Apply on a preview: waits until the record changes (applied / attention)
  const apply = fillWait({ fill: { state: 'preview', updated_at: 't5' } })
  assert.equal(fillWaitStep(apply, { fill: { state: 'preview', updated_at: 't5', busy: true } }).done, false)
  assert.equal(fillWaitStep(apply, { fill: { state: 'applied', updated_at: 't6' } }).done, true)
})

test('F-112: one polling budget per record (waitKey shared by link/button/auto waits)', () => {
  const linked = { status: 'linked', fill: { state: 'not_filled', updated_at: null } }
  const link = fillWait(linked, true)
  assert.equal(link.key, waitKey(linked))
  assert.equal(autoFillWait(linked, link.key), null)
  const working = { status: 'linked', fill: { state: 'working', busy: true, updated_at: 't1' } }
  assert.notEqual(autoFillWait(working, link.key), null)
  assert.equal(autoFillWait(working, waitKey(working)), null)
  const seen = new Set([waitKey(working), waitKey(linked)])
  assert.equal(autoFillWait(working, seen), null)          // a late older response cannot rearm
  assert.notEqual(autoFillWait({ status: 'linked', fill: { state: 'working', busy: true, updated_at: 't2' } }, seen), null)
})

test('F-113: a failed reload keeps the wait going, bounded, then stops with a visible note', () => {
  const m = fillWait({ fill: { state: 'preview', updated_at: 't0' } })
  const err = new Error('HTTP 503')
  let s = fillWaitStep(m, null, err)
  assert.deepEqual(s, { done: false, polls: 1, errors: 1, note: null })
  s = fillWaitStep({ ...m, polls: s.polls, errors: s.errors }, { fill: { state: 'working', busy: true, updated_at: 't0' } })
  assert.deepEqual(s, { done: false, polls: 2, errors: 0, note: null })
  let w = { ...m }
  for (let i = 1; i <= FILL_WAIT_MAX_ERRORS; i++) {
    s = fillWaitStep(w, null, err)
    w = { ...w, polls: s.polls, errors: s.errors }
    assert.equal(s.done, i === FILL_WAIT_MAX_ERRORS)
  }
  assert.match(s.note, /Couldn't check the estimate status \(HTTP 503\)\. Press Refresh/)
  const a = autoFillWait({ status: 'linked', fill: null }, null)
  assert.match(fillWaitStep({ ...a, errors: FILL_WAIT_MAX_ERRORS - 1 }, null, err).note, /Couldn't check/)
  assert.equal(fillWaitStep({ ...a, polls: FILL_WAIT_MAX_POLLS - 1 }, null, err).done, true)
})

test('F-134: fixByHandText names the earlier estimate and promises only no automatic Undo', () => {
  const t = fixByHandText({ estimate_id: 901, estimate: { id: 901, title: 'Bath remodel' } })
  assert.ok(t.includes('Bath remodel'))
  assert.ok(t.includes("can't undo its earlier change"))
  assert.ok(!/won.t change it again/.test(t))
  assert.ok(fixByHandText({ estimate_id: 901 }).includes('Estimate 901'))
  assert.ok(fixByHandText(null).includes('the estimate'))
})

test('E6b: type guess text and every-line options (suggested first)', () => {
  assert.equal(typeGuessText({ item_type: 'Faucet' }), 'Looks like: Faucet')
  assert.equal(typeGuessText({ item_type: null }), 'Type not identified')
  assert.equal(typeGuessText({ item_type: '  ' }), 'Type not identified')
  assert.equal(typeGuessText(null), 'Type not identified')
  const plan = { lines: [{ key: '1.0', title: 'Tub/Shower Fixtures and Valve' }, { key: '1.1', title: 'Faucet - Bathroom' },
    { key: '0.0', title: 'Niche' }, null, { title: 'no key' }] }
  const o = lineOptions(plan, { candidates: [{ key: '1.1', title: 'Faucet - Bathroom' }] })
  assert.deepEqual(o.suggested.map((c) => c.key), ['1.1'])
  assert.deepEqual(o.others.map((c) => c.key), ['1.0', '0.0'])
  const none = lineOptions(plan, { candidates: [] })
  assert.deepEqual(none.suggested, [])
  assert.equal(none.others.length, 3)
  // A plan stored before E6b (no lines): suggestions only.
  assert.deepEqual(lineOptions({}, { candidates: [{ key: '1.1' }] }).others, [])
  assert.deepEqual(lineOptions(null, null), { suggested: [], others: [] })
  assert.deepEqual(flagTexts(['remembered']), ['Placed like last time'])
})

test('R6: fixByHandText names what was changed in FieldPulse when known', () => {
  const t = fixByHandText({ estimate_id: 901, estimate: { id: 901, title: 'Bath remodel' },
    edited_changes: ['the status changed (Sent → Accepted)', ' ', 7] })
  assert.ok(t.startsWith('It was changed in FieldPulse after the app filled it: the status changed (Sent → Accepted). '))
  assert.ok(t.includes("can't undo its earlier change to Bath remodel"))
  const many = fixByHandText({ edited_changes: ['a', 'b', 'c', 'd', 'e', 'f', 'g'] })
  assert.ok(many.includes('a; b; c; d; e; and 2 more.'))
  assert.ok(!fixByHandText({ edited_changes: [] }).includes('changed in FieldPulse after'))
  assert.ok(!fixByHandText({ edited_changes: 'x' }).includes('changed in FieldPulse after'))
})

test('O2: a fill_eligible Onyx document waits for its first preview like a linked cart', () => {
  assert.equal(autoFillExpected({ status: 'done', fill_eligible: true, fill: { state: 'not_filled' } }), true)
  assert.equal(autoFillExpected({ status: 'done', fill_eligible: false, fill: {} }), false)
  assert.equal(autoFillExpected({ status: 'done', fill: {} }), false)
  assert.equal(autoFillExpected({ status: 'done', fill_eligible: true,
    fill: { raw_state: 'preview', updated_at: 't1' } }), false)
})

test('compareRows: blank template filled (Onyx)', () => {
  const rows = compareRows('Base Size- L x W\nBase Height- Low, Mid, High\nBase Color-\nDrain- LH, RH, center',
    'Base Size- 60" x 36"\nBase Height- Mid\nBase Color- White\nDrain- center\nWall Color- Biscuit')
  assert.deepEqual(rows, [
    { label: 'Base Size', now: 'L x W', after: '60" x 36"', changed: true },
    { label: 'Base Height', now: 'Low, Mid, High', after: 'Mid', changed: true },
    { label: 'Base Color', now: '', after: 'White', changed: true },
    { label: 'Drain', now: 'LH, RH, center', after: 'center', changed: true },
    { label: 'Wall Color', now: null, after: 'Biscuit', changed: true },
  ])
})

test('compareRows: reordered / old-only labels; a label written differently falls back (F-229)', () => {
  assert.deepEqual(compareRows('Brand- Moen\nNotes- call first\r\n', 'Brand- Moen\nModel- 7594\nColor- Not listed'), [
    { label: 'Brand', now: 'Moen', after: 'Moen', changed: false },
    { label: 'Model', now: null, after: '7594', changed: true },
    { label: 'Color', now: null, after: 'Not listed', changed: true },
    { label: 'Notes', now: 'call first', after: null, changed: true },
  ])
  // Separator, label case, spacing after the separator, line order: not visible in a table -> two blocks.
  assert.equal(compareRows('Color: Chrome', 'Color- Chrome'), null)
  assert.equal(compareRows('BRAND- Moen', 'Brand- Moen'), null)
  assert.equal(compareRows('Brand-  Moen', 'Brand- Moen'), null)
  assert.equal(compareRows('Brand- Moen\nModel- 1', 'Model- 1\nBrand- Moen'), null)
  // Blank or indented lines inside the text: two blocks. CRLF and end-of-line spaces are ignored.
  assert.equal(compareRows('Brand- Moen\n\nModel- 1', 'Brand- Moen\nModel- 1'), null)
  assert.equal(compareRows('  Brand- Moen', 'Brand- Moen'), null)
  assert.deepEqual(compareRows('Brand- Moen  \r\nModel- 1\r\n', 'Brand- Moen\nModel- 2'), [
    { label: 'Brand', now: 'Moen', after: 'Moen', changed: false },
    { label: 'Model', now: '1', after: '2', changed: true },
  ])
  // Spaces inside a value are a difference (cells keep them).
  assert.equal(compareRows('Brand- Moen  Inc', 'Brand- Moen Inc')[0].changed, true)
})

test('compareRows: "Drain- center" vs "Drain-", values with dashes, separators that are not labels', () => {
  assert.deepEqual(compareRows('Drain-', 'Drain- center'), [{ label: 'Drain', now: '', after: 'center', changed: true }])
  assert.deepEqual(compareRows('Drain- center', 'Drain- center'), [{ label: 'Drain', now: 'center', after: 'center', changed: false }])
  assert.deepEqual(compareRows('Drain- Center', 'Drain- center')[0].changed, true)
  assert.deepEqual(compareRows('', 'Model- K-1234-4-CP')[0], { label: 'Model', now: null, after: 'K-1234-4-CP', changed: true })
  // A value that becomes blank is a change ('' shown as "Blank").
  assert.deepEqual(compareRows('Base Size- L x W', 'Base Size-'), [{ label: 'Base Size', now: 'L x W', after: '', changed: true }])
  // Blank on both sides and unchanged: left out (UI-28).
  assert.deepEqual(compareRows('Base Color-\nDrain- LH', 'Base Color-\nDrain- center'),
    [{ label: 'Drain', now: 'LH', after: 'center', changed: true }])
  // "Self-closing" / "3-day" are text, not labels; a long sentence before ":" is not a label.
  assert.equal(compareRows('Self-closing hinge', '3-day install'), null)
  assert.equal(compareRows('', 'Customer wants the drain moved left: ok'), null)
})

test('compareRows: free text falls back to null; mixed lines keep the unlabelled ones as their own rows', () => {
  assert.equal(compareRows('Moen faucet, chrome', 'Kohler faucet, nickel'), null)
  assert.equal(compareRows(null, undefined), null)
  assert.equal(compareRows('', ''), null)
  assert.deepEqual(compareRows('Brand- A\nInstall by Tuesday', 'Brand- Moen\nInstall by Tuesday\nNew line here'), [
    { label: 'Brand', now: 'A', after: 'Moen', changed: true },
    { label: null, now: 'Install by Tuesday', after: 'Install by Tuesday', changed: false },
    { label: null, now: null, after: 'New line here', changed: true },
  ])
  assert.deepEqual(compareRows('Old note\nBrand- A', 'Brand- B'), [
    { label: 'Brand', now: 'A', after: 'B', changed: true },
    { label: null, now: 'Old note', after: null, changed: true },
  ])
})

test('compareRows: a repeated label is matched by its nth use', () => {
  assert.deepEqual(compareRows('Note- a\nNote- b', 'Note- a\nNote- c\nNote- d'), [
    { label: 'Note', now: 'a', after: 'a', changed: false },
    { label: 'Note', now: 'b', after: 'c', changed: true },
    { label: 'Note', now: null, after: 'd', changed: true },
  ])
})

// F-227: the server's real blocks (onyx_order / estimate_fill._new_description, generated 2026-12-29).
const ONYX_KIT = 'Base Size- 60" x 36"\nBase Height-\nBase Color- White\nDrain-\nWall Style-\nWall Height-\nWall Color-'
const ONYX_ACC = 'Onyx accessories:\n- 1 x Corner Seat (White Gloss)'

test('F-227 / UI-33: accessories heading written on an empty line is ONE changed row with its items', () => {
  assert.deepEqual(compareRows('', ONYX_ACC), [
    { label: 'Onyx accessories', now: null, after: '- 1 x Corner Seat (White Gloss)', changed: true },
  ])
})

test('UI-33: a heading keeps all its item lines; a real empty field stays blank', () => {
  const two = 'Onyx accessories:\n- 1 x Corner Seat (White Gloss)\n- 2 x Niche (White)'
  assert.deepEqual(compareRows(ONYX_ACC, two), [
    { label: 'Onyx accessories', now: '- 1 x Corner Seat (White Gloss)',
      after: '- 1 x Corner Seat (White Gloss)\n- 2 x Niche (White)', changed: true },
  ])
  assert.deepEqual(compareRows(two, two), [
    { label: 'Onyx accessories', now: two.split('\n').slice(1).join('\n'), after: two.split('\n').slice(1).join('\n'), changed: false },
  ])
  // "Drain-" followed by a labelled line is an empty field, not a heading.
  assert.deepEqual(compareRows('Drain- LH', 'Drain-\nWall Style- Subway'), [
    { label: 'Drain', now: 'LH', after: '', changed: true },
    { label: 'Wall Style', now: null, after: 'Subway', changed: true },
  ])
  // Heading vs the same value on the label's own line: can't show it as a row -> the two blocks.
  assert.equal(compareRows('Onyx accessories: - 1 x Seat', 'Onyx accessories:\n- 1 x Seat'), null)
  // Heading vs another value on the label's line: a changed row.
  assert.equal(compareRows('Onyx accessories: none', ONYX_ACC)[0].changed, true)
})

test('F-227: blank Onyx labels added to an empty line are changed rows ("Not there" -> "Blank")', () => {
  const rows = compareRows('', ONYX_KIT)
  assert.equal(rows.length, 7)
  assert.ok(rows.every((r) => r.changed && r.now === null))
  assert.deepEqual(rows.filter((r) => r.after === '').map((r) => r.label),
    ['Base Height', 'Drain', 'Wall Style', 'Wall Height', 'Wall Color'])
})

test('F-227: old "Walls Style-/Walls Color-/Walls Height-" lines replaced show as removed', () => {
  const rows = compareRows('Walls Style-\nWalls Color-\nWalls Height-', ONYX_KIT)
  assert.equal(rows.length, 10)
  assert.ok(rows.every((r) => r.changed))
  assert.deepEqual(rows.slice(7), [
    { label: 'Walls Style', now: '', after: null, changed: true },
    { label: 'Walls Color', now: '', after: null, changed: true },
    { label: 'Walls Height', now: '', after: null, changed: true },
  ])
})

test('F-228: several labels on one line falls back to the two blocks', () => {
  const old = 'Base Size- L x W Base Height- Low, Mid, High Base Color- Drain- LH, RH, center'
  assert.equal(compareRows(old, ONYX_KIT), null)
  assert.equal(compareRows('Brand- Moen', 'Brand- Moen Model- 1'), null)
})

test('compareRows: every difference shows (randomised: a table row changed, or null)', () => {
  // Rebuild each side from the rows; a text the table claims is unchanged must equal the other side.
  const parts = ['Brand- Moen', 'Brand-', 'Model- 7594', 'Color: Chrome', 'Color- Chrome', 'note', '', '  x',
    'Drain- LH Base Size- 1', 'Onyx accessories:', '- 1 x Seat', 'BRAND- Moen', '- 2 x Niche',
    'Onyx accessories: - 1 x Seat', 'Onyx accessories- - 1 x Seat', 'Drain-']
  let seed = 7
  // 32-bit LCG with exact integer math (round 3: the old float version repeated after a few dozen values).
  const rnd = (n) => { seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0; return Math.floor((seed / 4294967296) * n) }
  const pickText = () => Array.from({ length: rnd(5) }, () => parts[rnd(parts.length)]).join(rnd(2) ? '\n' : '\r\n')
  const canon = (t) => t.replace(/\r\n?/g, '\n').split('\n').map((l) => l.trimEnd()).join('\n').trim()
  for (let i = 0; i < 20000; i++) {
    const a = pickText(); const b = pickText()
    const rows = compareRows(a, b)
    if (!rows) continue
    if (!rows.some((r) => r.changed)) assert.equal(canon(a), canon(b), JSON.stringify([a, b]))
    // Nothing hidden: every line with a value (each heading item too) is shown in its column.
    for (const [text, side] of [[a, 'now'], [b, 'after']]) {
      for (const L of canon(text).split('\n')) {
        if (!L || /[-:]$/.test(L)) continue // a bare label: a Blank cell, or dropped when blank on both sides (UI-28)
        assert.ok(rows.some((r) => r[side] !== null && r[side] !== '' && (r[side].split('\n').includes(L)
          || (r.label !== null && L.includes(r.label) && L.endsWith(r[side])))), JSON.stringify([a, b, L]))
      }
    }
  }
})

test('F-230 / UI-32: Before / After only when the plan was really written, never while Apply is offered', () => {
  for (const raw of ['preview', 'dry_run', 'failed', 'refused', 'attention', 'off', 'restored', 'needs_estimate', '', undefined]) {
    assert.equal(fillPlanWritten({ raw_state: raw, can_apply: false }), false, String(raw))
    assert.equal(fillPlanWritten({ raw_state: raw, can_apply: true }), false, String(raw))
  }
  assert.equal(fillPlanWritten({ raw_state: 'applied', can_apply: false }), true)
  assert.equal(fillPlanWritten({ raw_state: 'applying', can_apply: false }), false)
  assert.equal(fillPlanWritten({ raw_state: 'applied', can_apply: true }), false)
  assert.equal(fillPlanWritten({ raw_state: 'applying', can_apply: true }), false)
  assert.equal(fillPlanWritten(null), false)
  assert.equal(fillPlanWritten(undefined), false)
})

test('addedBelow: kept text split into his text and our block (UI-27)', () => {
  assert.equal(addedBelow('His note\r\n', 'His note\n\nBrand- Moen'), 'Brand- Moen')
  assert.equal(addedBelow('His note', 'Other\n\nBrand- Moen'), null)
  assert.equal(addedBelow('', 'Brand- Moen'), null)
  assert.equal(addedBelow('His note', 'His note\n\n'), null)
})
