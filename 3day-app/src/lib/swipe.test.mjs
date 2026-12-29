// node --test src/lib/swipe.test.mjs  (pure gesture math for ui.jsx SwipeRow)
import test from 'node:test'
import assert from 'node:assert/strict'
import { ACTION_WIDTH, LOCK_PX, OPEN_RATIO, dragOffset, settleOpen, swipeLock } from './swipe.js'

test('constants match the spec', () => {
  assert.equal(ACTION_WIDTH, 88)
  assert.equal(LOCK_PX, 8)
  assert.equal(OPEN_RATIO, 0.4)
})

test('swipeLock: undecided under 8 px, then the bigger axis; ties go to scrolling', () => {
  assert.equal(swipeLock(0, 0), null)
  assert.equal(swipeLock(-7, 7), null)
  assert.equal(swipeLock(-8, 2), 'x')
  assert.equal(swipeLock(9, -3), 'x')
  assert.equal(swipeLock(2, 8), 'y')
  assert.equal(swipeLock(-3, -30), 'y')
  assert.equal(swipeLock(10, 10), 'y')
  assert.equal(swipeLock(NaN, undefined), null)
})

test('dragOffset clamps to [-width, 0]', () => {
  assert.equal(dragOffset(0, -20), -20)
  assert.equal(dragOffset(0, 30), 0)
  assert.equal(dragOffset(0, -500), -88)
  assert.equal(dragOffset(-88, 30), -58)
  assert.equal(dragOffset(-88, 200), 0)
  assert.equal(dragOffset(-88, -10), -88)
  assert.equal(dragOffset(0, -50, 40), -40)
})

test('settleOpen: open only past 40% of the action width', () => {
  assert.equal(settleOpen(0), false)
  assert.equal(settleOpen(-35), false)   // 35 < 35.2
  assert.equal(settleOpen(-35.2), true)
  assert.equal(settleOpen(-88), true)
  assert.equal(settleOpen(-10, 20), true)
  assert.equal(settleOpen(undefined), false)
})
