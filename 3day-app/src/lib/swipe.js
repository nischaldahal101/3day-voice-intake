// Swipe gesture math for list rows (pure; no DOM). Used only by screens/ui.jsx SwipeRow.
// Two optional sides: 'trailing' = swipe LEFT, the action sits on the right (Delete);
// 'leading' = swipe RIGHT, the action sits on the left (Rename, quick records only).
// Offsets: 0 = closed, -width = trailing open, +width = leading open.
// test: node --test src/lib/swipe.test.mjs

export const ACTION_WIDTH = 88 // px: the action behind the row (either side)
export const LOCK_PX = 8       // movement before we decide horizontal vs vertical
export const OPEN_RATIO = 0.4  // released past 40% of the action width -> stays open
export const EDGE_PX = 24      // a right swipe starting this close to the left screen edge is the
                               // system's (iOS back gesture): never opens the leading action

// Direction lock from the movement since pointerdown: null (not decided yet), 'x' (a swipe:
// we take it) or 'y' (a scroll: the browser keeps it, we do nothing). A tie counts as 'y' so
// diagonal flicks never block scrolling.
export function swipeLock(dx, dy, lockPx = LOCK_PX) {
  const ax = Math.abs(Number(dx) || 0)
  const ay = Math.abs(Number(dy) || 0)
  if (Math.max(ax, ay) < lockPx) return null
  return ax > ay ? 'x' : 'y'
}

// True when a press at screen x on a row at offset `start` is in the left edge zone of a CLOSED row.
export function inEdgeZone(x, start = 0, edgePx = EDGE_PX) {
  const n = Number(x)
  return !(Number(start) || 0) && Number.isFinite(n) && n < edgePx
}

// Which side ONE drag works on, decided once at the direction lock and kept until release (a drag
// never crosses from one side to the other). An open row keeps its own side (dragging back only
// closes it). A closed row takes the side the finger moved towards, if that side is enabled; a
// right swipe from the edge zone never takes the leading side. null = the drag moves nothing.
// sides = { leading: bool, trailing: bool, edge: bool (the press was inEdgeZone) }
export function swipeSide(start, dx, sides = {}) {
  const s = Number(start) || 0
  if (s > 0) return 'leading'
  if (s < 0) return 'trailing'
  const d = Number(dx) || 0
  if (d < 0) return sides.trailing ? 'trailing' : null
  if (d > 0) return sides.leading && !sides.edge ? 'leading' : null
  return null
}

// Row offset while dragging on `side`: start + finger movement, clamped to that side's range
// (trailing [-width, 0], leading [0, width]; no side = 0). No overshoot past the action, no
// crossing 0 into the other side.
export function dragOffset(start, dx, side = 'trailing', width = ACTION_WIDTH) {
  const v = (Number(start) || 0) + (Number(dx) || 0)
  if (side === 'trailing') return v > 0 ? 0 : (v < -width ? -width : v)
  if (side === 'leading') return v < 0 ? 0 : (v > width ? width : v)
  return 0
}

// On release: true = stays open (on the side of the offset), false = snaps back. Either sign.
// A full swipe only opens the action; nothing ever fires on release.
export function settleOpen(offset, width = ACTION_WIDTH, ratio = OPEN_RATIO) {
  return Math.abs(Number(offset) || 0) >= width * ratio
}
