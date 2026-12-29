// Swipe-left-to-delete gesture math (pure; no DOM). Used only by screens/ui.jsx SwipeRow.
// test: node --test src/lib/swipe.test.mjs

export const ACTION_WIDTH = 88 // px: the red Delete action behind the row
export const LOCK_PX = 8       // movement before we decide horizontal vs vertical
export const OPEN_RATIO = 0.4  // released past 40% of the action width -> stays open

// Direction lock from the movement since pointerdown: null (not decided yet), 'x' (a swipe:
// we take it) or 'y' (a scroll: the browser keeps it, we do nothing). A tie counts as 'y' so
// diagonal flicks never block scrolling.
export function swipeLock(dx, dy, lockPx = LOCK_PX) {
  const ax = Math.abs(Number(dx) || 0)
  const ay = Math.abs(Number(dy) || 0)
  if (Math.max(ax, ay) < lockPx) return null
  return ax > ay ? 'x' : 'y'
}

// Row offset while dragging: start (0 closed, -width open) + finger movement, clamped to
// [-width, 0] (no right overshoot, no pulling past the action).
export function dragOffset(start, dx, width = ACTION_WIDTH) {
  const v = (Number(start) || 0) + (Number(dx) || 0)
  if (v > 0) return 0
  if (v < -width) return -width
  return v
}

// On release: true = stays open, false = snaps back.
export function settleOpen(offset, width = ACTION_WIDTH, ratio = OPEN_RATIO) {
  return -(Number(offset) || 0) >= width * ratio
}
