// node --test src/lib/carts.test.mjs  (pure helpers; no DOM, no network). Made-up data.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  FP_STATE_LABEL, cartBadge, cartMoney, cartStatusLabel, fpStateLabel, matchPending, matchText, count, deleteCartPrompt, expiryText, groupByRoom, itemTitle, itemTypeView, TYPE_UNKNOWN,
  lineTotal, parseCartsHash, qtyText, safeLink, toCents,
  FILL_STATE_LABEL, fillStateLabel, fillBusy, flagTexts, costChangeText, estimateLabel, productLabel, lineLabel,
  applyPrompt, undoPrompt, fixByHandText,
  FILL_WAIT_MAX_ERRORS, FILL_WAIT_MAX_POLLS, autoFillExpected, autoFillWait, fillWait, fillWaitStep,
  shouldWaitForFill, waitKey, typeGuessText, lineOptions,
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
  assert.deepEqual(flagTexts(['no_price', 'odd', 3]), ['No price in the cart, so your cost was not changed', 'odd'])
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
