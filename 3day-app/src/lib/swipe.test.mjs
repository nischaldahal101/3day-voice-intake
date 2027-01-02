// node --test src/lib/swipe.test.mjs  (pure gesture math for ui.jsx SwipeRow)
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  ACTION_WIDTH, EDGE_PX, LOCK_PX, OPEN_RATIO, dragOffset, inEdgeZone, settleOpen, swipeLock, swipeSide,
} from './swipe.js'

test('constants match the spec', () => {
  assert.equal(ACTION_WIDTH, 88)
  assert.equal(LOCK_PX, 8)
  assert.equal(OPEN_RATIO, 0.4)
  assert.equal(EDGE_PX, 24)
})

test('swipeLock: undecided under 8 px, then the bigger axis; ties go to scrolling (both directions)', () => {
  assert.equal(swipeLock(0, 0), null)
  assert.equal(swipeLock(-7, 7), null)
  assert.equal(swipeLock(7, -7), null)
  assert.equal(swipeLock(-8, 2), 'x')
  assert.equal(swipeLock(8, 2), 'x')
  assert.equal(swipeLock(9, -3), 'x')
  assert.equal(swipeLock(2, 8), 'y')
  assert.equal(swipeLock(-3, -30), 'y')
  assert.equal(swipeLock(10, 10), 'y')
  assert.equal(swipeLock(NaN, undefined), null)
})

test('dragOffset trailing (default) clamps to [-width, 0]', () => {
  assert.equal(dragOffset(0, -20), -20)
  assert.equal(dragOffset(0, 30), 0)
  assert.equal(dragOffset(0, -500), -88)
  assert.equal(dragOffset(-88, 30), -58)
  assert.equal(dragOffset(-88, 200), 0)       // never crosses into the leading side
  assert.equal(dragOffset(-88, -10), -88)
  assert.equal(dragOffset(0, -50, 'trailing', 40), -40)
})

test('dragOffset leading clamps to [0, width]; no side moves nothing', () => {
  assert.equal(dragOffset(0, 20, 'leading'), 20)
  assert.equal(dragOffset(0, -30, 'leading'), 0)
  assert.equal(dragOffset(0, 500, 'leading'), 88)
  assert.equal(dragOffset(88, -30, 'leading'), 58)
  assert.equal(dragOffset(88, -200, 'leading'), 0) // never crosses into Delete
  assert.equal(dragOffset(88, 10, 'leading'), 88)
  assert.equal(dragOffset(0, 50, 'leading', 40), 40)
  assert.equal(dragOffset(0, 50, null), 0)
  assert.equal(dragOffset(0, -50, null), 0)
})

test('settleOpen: open only past 40% of the action width, either side; a full swipe only opens', () => {
  assert.equal(settleOpen(0), false)
  assert.equal(settleOpen(-35), false)   // 35 < 35.2
  assert.equal(settleOpen(-35.2), true)
  assert.equal(settleOpen(-88), true)
  assert.equal(settleOpen(35), false)
  assert.equal(settleOpen(35.2), true)
  assert.equal(settleOpen(88), true)
  assert.equal(settleOpen(-10, 20), true)
  assert.equal(settleOpen(undefined), false)
})

test('inEdgeZone: closed row, press under 24 px from the left edge', () => {
  assert.equal(inEdgeZone(0), true)
  assert.equal(inEdgeZone(23.9), true)
  assert.equal(inEdgeZone(24), false)
  assert.equal(inEdgeZone(200), false)
  assert.equal(inEdgeZone(10, 88), false)  // an open row: not the edge rule
  assert.equal(inEdgeZone(10, -88), false)
  assert.equal(inEdgeZone(undefined), false)
})

test('swipeSide: decided once; open rows keep their side; enabled sides only; edge never leads', () => {
  const both = { leading: true, trailing: true }
  assert.equal(swipeSide(0, -9, both), 'trailing')
  assert.equal(swipeSide(0, 9, both), 'leading')
  assert.equal(swipeSide(0, 9, { trailing: true }), null)        // customer rows never move right
  assert.equal(swipeSide(0, -9, { leading: true }), null)        // rename-only row (no Delete right)
  assert.equal(swipeSide(0, -9, { leading: true, trailing: false }), null)
  assert.equal(swipeSide(0, 9, { leading: true, edge: true }), null) // iOS back gesture zone
  assert.equal(swipeSide(0, -9, { trailing: true, edge: true }), 'trailing') // left swipe from the edge is fine
  assert.equal(swipeSide(88, -40, both), 'leading')  // open leading dragged left: still leading (closes)
  assert.equal(swipeSide(-88, 40, both), 'trailing')
  assert.equal(swipeSide(0, 0, both), null)
  assert.equal(swipeSide(0, 9), null)                // no options = trailing only, right = nothing
})

test('one drag never crosses sides: lock right, then the finger goes far left', () => {
  const side = swipeSide(0, 9, { leading: true, trailing: true })
  assert.equal(side, 'leading')
  assert.equal(dragOffset(0, -300, side), 0)
  assert.equal(settleOpen(dragOffset(0, -300, side)), false)
})
