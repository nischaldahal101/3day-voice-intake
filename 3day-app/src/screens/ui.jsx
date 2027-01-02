import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowLeft, Pencil, Trash2 } from 'lucide-react'
import { ACTION_WIDTH, dragOffset, inEdgeZone, settleOpen, swipeLock, swipeSide } from '../lib/swipe.js'
import { groupByDate } from '../lib/infiniteList.js'
import { cleanMeta } from '../lib/format.js'

// C1 (2026-12-02): the one place screens get icons from. Icons are Lucide (lucide-react, ISC),
// imported by name so the build keeps only the ones used. Every icon is decorative: aria-hidden,
// never focusable, sized in em so it follows the text; the visible text (or the aria-label of an
// icon-only button) is what assistive tech reads.

// <Icon icon={Trash2} />
export function Icon({ icon: Glyph, className = '' }) {
  if (!Glyph) return null
  return (
    <Glyph aria-hidden="true" focusable="false" strokeWidth={2.25}
      className={className ? `icon ${className}` : 'icon'} />
  )
}

// A button with an icon before its visible label (`iconEnd`: one after it, e.g. a chevron on a button
// that opens another screen). Everything else (className, disabled, onClick, aria-*) is passed through
// unchanged, so swapping <button> for <Btn icon={X}> changes nothing else.
export function Btn({ icon, iconEnd, children, className = 'btn', ...rest }) {
  return (
    <button className={className} {...rest}>
      {icon ? <Icon icon={icon} /> : null}
      {children}
      {iconEnd ? <Icon icon={iconEnd} className="icon-end" /> : null}
    </button>
  )
}

// An icon-only button. `label` is required: it becomes the aria-label. CSS keeps it 44 x 44.
export function IconButton({ icon, label, className = '', ...rest }) {
  return (
    <button aria-label={label} className={className ? `icon-btn ${className}` : 'icon-btn'} {...rest}>
      <Icon icon={icon} />
    </button>
  )
}

// The white Back button in every screen's gradient header.
export function BackButton({ onClick, disabled }) {
  return <IconButton icon={ArrowLeft} label="Back" className="topbar-back" onClick={onClick} disabled={disabled} />
}

// C1b: a card that folds, like "Details for troubleshooting". A native <details> (keyboard + screen
// readers for free), OPEN by default. The summary row holds the title + status badge only: buttons are
// never put inside a <summary> (nested interactive content); `actions` sit right under it, first thing
// in the body. React sets `open` only from `defaultOpen`, so re-renders (polling) keep the user's choice.
// `summary` (2026-12-29): one muted line under the title, readable while the card is folded
// ("5 items · $2,537.12", the estimate's name). Without it the summary row is exactly as before.
export function Section({ title, badge = null, summary = null, actions = null, defaultOpen = true, className = '', children }) {
  const head = <h3 className="admin-card-title fold-title">{title}{badge}</h3>
  return (
    <details className={className ? `admin-card fold-card ${className}` : 'admin-card fold-card'} open={defaultOpen}>
      <summary className="fold-summary">
        {summary ? <span className="fold-head">{head}<span className="fold-sub">{summary}</span></span> : head}
      </summary>
      {actions ? <div className="card-actions fold-actions">{actions}</div> : null}
      {children}
    </details>
  )
}

// ---- Phone rows (vendor documents UI-1, 2026-12-29) -----------------------------------------
// The ONE row pattern for item lists (material list, Onyx order, document lines, Fill card), like
// iPhone Reminders / Wallet, at every width:
//   line 1 = title (semibold) + amount right-aligned; line 2 = muted meta joined by " · " (empty
//   values left out: lib/format.cleanMeta, no "—", no per-cell labels); flags = small amber pills;
//   `children` = anything under it (a fold, a select, old / new text); `trailing` = one 44 px button.
// <ItemRows label="Onyx Collection"><ItemRow title=… amount=… meta={[sku, 'Qty 2']} flags={[…]} /></ItemRows>
export function ItemRows({ label, children, className = '' }) {
  return <ul className={className ? `item-rows ${className}` : 'item-rows'} aria-label={label}>{children}</ul>
}

export function ItemRow({ title, amount = null, meta = [], flags = [], trailing = null, children }) {
  const bits = cleanMeta(meta)
  const pills = cleanMeta(flags)
  const hasAmount = amount !== null && amount !== undefined && amount !== '' && amount !== false
  return (
    <li className="item-row">
      <div className="item-row-main">
        <div className="item-row-line1">
          <span className="item-row-title">{title}</span>
          {hasAmount && <span className="item-row-amount">{amount}</span>}
        </div>
        {bits.length > 0 && (
          <div className="item-row-meta">
            {bits.map((b, i) => <span key={i}>{i > 0 ? ' \u00b7 ' : ''}{b}</span>)}
          </div>
        )}
        {pills.length > 0 && (
          <div className="item-row-flags">{pills.map((f, i) => <span key={i} className="item-flag">{f}</span>)}</div>
        )}
        {children}
      </div>
      {trailing ? <div className="item-row-trailing">{trailing}</div> : null}
    </li>
  )
}

// UI-6 (chunk 2): Settings-style rows, label left + value right, one line each (they wrap at 320 px).
// Rows without a value (null / '' / the old "—") are left out, like Wallet's pass details.
// <InfoRows rows={[{ label: 'Vendor', value: 'Onyx' }, { label: 'Total', value: '$5.00', strong: true }]} />
export function InfoRows({ rows, className = '' }) {
  const list = (Array.isArray(rows) ? rows : []).filter((r) => r && r.value !== null && r.value !== undefined &&
    r.value !== false && !(typeof r.value === 'string' && (!r.value.trim() || r.value.trim() === '\u2014')))
  if (!list.length) return null
  return (
    <dl className={className ? `info-rows ${className}` : 'info-rows'}>
      {list.map((r, i) => (
        <div key={i} className={r.strong ? 'info-row is-strong' : 'info-row'}>
          <dt>{r.label}</dt>
          <dd>{r.value}</dd>
        </div>
      ))}
    </dl>
  )
}

// UI-2: a round 44 px action link with a caption under it, like Contacts' call / mail / map.
// `label` is what VoiceOver reads (e.g. "Call (555) 010-2030"); the caption is short visible text.
export function RoundLink({ icon, label, caption, href, external = false }) {
  if (!href) return null
  return (
    <a className="round-link" href={href} aria-label={label}
      {...(external ? { target: '_blank', rel: 'noopener noreferrer' } : {})}>
      <span className="round-link-circle"><Icon icon={icon} /></span>
      <span className="round-link-text" aria-hidden="true">{caption}</span>
    </a>
  )
}

// ---- SwipeRow: iOS-style swipe actions on list rows ------------------------------------------
// <SwipeRow onDelete={fn} deleteLabel="Delete <row name>" canDelete={bool}
//   leading={{ label: 'Rename quick record: <name>, <date>', text: 'Rename', icon: Pencil, onPress }}>
//   {the row}</SwipeRow>
// Two optional actions, each enabled on its own: drag the row LEFT to reveal the red Delete on the
// right (canDelete + onDelete), drag it RIGHT to reveal the leading action on the left (`leading`,
// e.g. Rename on quick records; null = the row never moves right). lib/swipe.js: direction lock
// after 8 px, released past 40% of 88 px = stays open, a full swipe only opens (nothing fires),
// one drag stays on the side it started (never crosses into the other action), a right swipe that
// starts < 24 px from the left screen edge on a closed row is left alone (iOS back gesture).
// A vertical move is left to the browser (touch-action: pan-y), a horizontal drag never clicks the
// row, a tap on an open row only closes it, and one row is open in the whole app at a time;
// scrolling, tapping elsewhere or Escape closes it. Each action is hidden (not focusable, not read)
// unless its side is showing. onDelete owns the confirm dialog and the error message; it may
// return a promise: while it runs the action shows "Deleting…" and is disabled, then the row
// closes (if it is still there). leading.onPress runs synchronously inside the tap (so it can
// focus a field and the iOS keyboard opens), then the row closes. No action enabled = the plain
// row, no gesture. Keyboard / VoiceOver users keep the screens' own Delete / Rename buttons.
let openRowClose = null // close() of the one open row

export function SwipeRow({ onDelete, deleteLabel = 'Delete', canDelete = true, leading = null, className = '', children }) {
  const [openSide, setOpenSide] = useState(null) // null | 'leading' | 'trailing'
  const [drag, setDrag] = useState(null)      // offset while a horizontal drag is under way
  const [busy, setBusy] = useState(false)
  const [closing, setClosing] = useState(null) // the side kept visible while the row slides shut
  const closingTimer = useRef(null)
  const rootRef = useRef(null)
  const gesture = useRef(null)                // { id, x, y, start, lock, side, edge }
  const openRef = useRef(null)                // the open side
  const dragSide = useRef(null)               // the side of the drag under way
  const busyRef = useRef(false)
  const swallow = useRef({ drag: false, wasOpen: false, timer: null })
  const mounted = useRef(true)
  const trailingOn = !!canDelete && typeof onDelete === 'function'
  const leadingOn = !!leading && typeof leading.onPress === 'function'
  const enabled = trailingOn || leadingOn

  const close = useCallback(() => {
    if (busyRef.current) return
    const side = openRef.current || dragSide.current
    openRef.current = null
    dragSide.current = null
    gesture.current = null
    setDrag(null)
    setOpenSide(null)
    setClosing(side)
    clearTimeout(closingTimer.current)
    closingTimer.current = setTimeout(() => { if (mounted.current) setClosing(null) }, 250)
    if (openRowClose === close) openRowClose = null
  }, [])

  const open = useCallback((side) => {
    if (openRowClose && openRowClose !== close) openRowClose()
    openRowClose = close
    openRef.current = side
    dragSide.current = null
    setDrag(null)
    setOpenSide(side)
  }, [close])

  useEffect(() => {
    mounted.current = true
    const sw = swallow.current
    return () => {
      mounted.current = false
      clearTimeout(sw.timer)
      clearTimeout(closingTimer.current)
      if (openRowClose === close) openRowClose = null
    }
  }, [close])

  // A refresh that turns off the side that is open, or the side being dragged (e.g. the row is no
  // longer deletable), snaps the row closed (F-239).
  useEffect(() => {
    if (!trailingOn) busyRef.current = false
    const s = openRef.current || dragSide.current
    if ((s === 'trailing' && !trailingOn) || (s === 'leading' && !leadingOn)) close()
  }, [trailingOn, leadingOn, close])

  // While open: scrolling, a press outside this row, or Escape closes it.
  useEffect(() => {
    if (!openSide) return undefined
    const onDown = (e) => { if (rootRef.current && !rootRef.current.contains(e.target)) close() }
    const onScroll = () => close()
    const onKey = (e) => { if (e.key === 'Escape') close() }
    document.addEventListener('pointerdown', onDown, true)
    document.addEventListener('scroll', onScroll, { capture: true, passive: true })
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('pointerdown', onDown, true)
      document.removeEventListener('scroll', onScroll, { capture: true })
      document.removeEventListener('keydown', onKey)
    }
  }, [openSide, close])

  // The click that follows a drag (or a tap on an open row) is swallowed. Armed per press and
  // disarmed shortly after release, so a later keyboard click is never eaten.
  const disarmSoon = () => {
    const sw = swallow.current
    clearTimeout(sw.timer)
    sw.timer = setTimeout(() => { sw.drag = false; sw.wasOpen = false }, 400)
  }

  const onPointerDown = (e) => {
    if (!enabled || busyRef.current) return
    if (e.pointerType === 'mouse' && e.button !== 0) return
    const sw = swallow.current
    clearTimeout(sw.timer)
    sw.drag = false
    sw.wasOpen = !!openRef.current
    const start = openRef.current === 'leading' ? ACTION_WIDTH : openRef.current === 'trailing' ? -ACTION_WIDTH : 0
    gesture.current = { id: e.pointerId, x: e.clientX, y: e.clientY, start, lock: null, side: null,
      edge: inEdgeZone(e.clientX, start) }
  }

  const onPointerMove = (e) => {
    const g = gesture.current
    if (!g || g.id !== e.pointerId) return
    const dx = e.clientX - g.x
    const dy = e.clientY - g.y
    if (!g.lock) {
      g.lock = swipeLock(dx, dy)
      if (!g.lock) return
      if (g.lock === 'y') { // a scroll: hands off (and an open row closes)
        gesture.current = null
        disarmSoon()
        if (openRef.current) close()
        return
      }
      swallow.current.drag = true
      // Decided once: this drag stays on this side until release (null = moves nothing).
      g.side = swipeSide(g.start, dx, { leading: leadingOn, trailing: trailingOn, edge: g.edge })
      if (!g.side) return
      dragSide.current = g.side
      if (openRowClose && openRowClose !== close) openRowClose()
      try { e.currentTarget.setPointerCapture(e.pointerId) } catch (_) { /* not supported */ }
    }
    if (!g.side) return
    setDrag(dragOffset(g.start, dx, g.side))
  }

  const onPointerUp = (e) => {
    const g = gesture.current
    if (!g || g.id !== e.pointerId) return
    gesture.current = null
    disarmSoon()
    if (g.lock !== 'x') return // a tap: the click handler decides
    if (!g.side) return       // a sideways move towards no action: nothing moved
    if (settleOpen(dragOffset(g.start, e.clientX - g.x, g.side))) open(g.side)
    else close()
  }

  const onPointerCancel = (e) => {
    const g = gesture.current
    if (!g || g.id !== e.pointerId) return
    gesture.current = null
    dragSide.current = null
    disarmSoon()
    setDrag(null) // back to where it was
  }

  const onClickCapture = (e) => {
    const sw = swallow.current
    if (!sw.drag && !sw.wasOpen) return
    e.preventDefault()
    e.stopPropagation()
    if (!sw.drag) close() // a tap on an open row only closes it
    sw.drag = false
    sw.wasOpen = false
  }

  const runDelete = async () => {
    if (busyRef.current || !trailingOn) return
    busyRef.current = true
    setBusy(true)
    try { await onDelete() } catch (_) { /* the caller shows its own error */ }
    busyRef.current = false
    if (!mounted.current) return
    setBusy(false)
    close()
  }

  // Synchronous on purpose: the caller focuses its field inside this tap (iOS keyboard).
  const runLeading = () => {
    if (busyRef.current || !leadingOn) return
    try { leading.onPress() } catch (_) { /* the caller shows its own error */ }
    close()
  }

  const offset = drag !== null ? drag
    : (openSide === 'leading' ? ACTION_WIDTH : openSide === 'trailing' ? -ACTION_WIDTH : 0)
  const trailingShown = trailingOn && (offset < 0 || busy || closing === 'trailing')
  const leadingShown = leadingOn && (offset > 0 || closing === 'leading')
  const contentClass = `swipe-row-content${drag !== null ? ' is-dragging' : ''}`
  return (
    <div ref={rootRef} className={className ? `swipe-row ${className}` : 'swipe-row'}>
      {leadingOn && (
        <button type="button" className={`swipe-action swipe-action-leading${leadingShown ? '' : ' is-hidden'}`}
          aria-label={leading.label || leading.text || 'Rename'} aria-hidden={leadingShown ? undefined : 'true'}
          tabIndex={leadingShown ? 0 : -1} onClick={runLeading}>
          <span className="swipe-action-circle"><Icon icon={leading.icon || Pencil} /></span>
          <span className="swipe-action-text">{leading.text || 'Rename'}</span>
        </button>
      )}
      {trailingOn && (
        <button type="button" className={`swipe-action${trailingShown ? '' : ' is-hidden'}`}
          aria-label={deleteLabel} aria-hidden={trailingShown ? undefined : 'true'} tabIndex={trailingShown ? 0 : -1}
          disabled={busy} aria-busy={busy || undefined} onClick={runDelete}>
          <span className="swipe-action-circle"><Icon icon={Trash2} /></span>
          <span className="swipe-action-text">{busy ? 'Deleting…' : 'Delete'}</span>
        </button>
      )}
      <div className={contentClass}
        style={offset ? { transform: `translateX(${offset}px)` } : undefined}
        onPointerDown={enabled ? onPointerDown : undefined}
        onPointerMove={enabled ? onPointerMove : undefined}
        onPointerUp={enabled ? onPointerUp : undefined}
        onPointerCancel={enabled ? onPointerCancel : undefined}
        onClickCapture={enabled ? onClickCapture : undefined}>
        {children}
      </div>
    </div>
  )
}

// ---- Continuous lists (lib/useInfiniteList.js) ------------------------------------------------
// <DateSections items={list.items} dateOf={(it) => it.created_at} renderRow={(it) => <SwipeRow key=…/>} />
// iPhone Contacts style: rows under sticky day headers ("Today", "Yesterday", "December 2026", ...,
// local time). Each section is its own rowgroup, so its header sticks only while its rows scroll by
// and the next header pushes it away. Rendered inside the screen's .admin-table (the wide-screen
// column header row stays above, the headers span the full table width).
export function DateSections({ items, dateOf, renderRow }) {
  return groupByDate(items, dateOf).map((sec) => (
    <div className="list-section" role="rowgroup" aria-label={sec.label} key={sec.key}>
      <div className="list-section-head" aria-hidden="true">{sec.label}</div>
      {sec.items.map(renderRow)}
    </div>
  ))
}

// The end of a continuous list: the invisible sentinel (in view 600 px early = next page), then one
// small muted line: "Loading…", "Couldn't load more. Try again", a "Load more" button while rows are
// left (also the fallback without IntersectionObserver), else "N consultations".
export function ListEnd({ list, one, many }) {
  if (!list.items || (list.items.length === 0 && !list.hasMore)) return null // the screen's empty state
  const n = list.total
  let body
  if (list.moreError) {
    body = (
      <p className="list-end is-error" role="alert">
        Couldn&rsquo;t load more.{' '}
        <button type="button" className="btn btn-tertiary list-end-btn" onClick={list.loadMore}>Try again</button>
      </p>
    )
  } else if (list.loading) {
    body = <p className="list-end" role="status">Loading…</p>
  } else if (list.hasMore) {
    body = (
      <p className="list-end">
        {list.items.length} of {n}{' '}
        <button type="button" className="btn btn-tertiary list-end-btn" onClick={list.loadMore}>Load more</button>
      </p>
    )
  } else {
    body = <p className="list-end">{n} {n === 1 ? one : many}</p>
  }
  return (
    <>
      {list.hasMore && !list.moreError && <div ref={list.sentinelRef} className="list-sentinel" aria-hidden="true" />}
      {body}
    </>
  )
}

// Quick record plain summary text (2026-12-30): `view` = lib/quickRecord.js quickSummaryView(...)
// (kind 'ok' | 'note' | 'failed'); per section (long recordings: "Key points", "Decisions", "Next
// steps") a real heading (`headingLevel`, default h4 under the caller's h3 "Summary"), its paragraphs,
// then its bullets as a list. Copy buttons stay with the caller (only for 'ok'). `extra` = one more
// muted sentence after a failure (Confirmation's next step).
export function PlainSummary({ view, extra = null, headingLevel = 4 }) {
  if (!view) return null
  if (view.kind === 'note') return <p className="plain-summary-p">{view.text}</p>
  if (view.kind !== 'ok') return <p className="plain-summary-failed">{view.text}{extra ? <> {extra}</> : null}</p>
  const H = `h${Math.min(6, Math.max(2, headingLevel))}`
  const sections = Array.isArray(view.sections) ? view.sections
    : [{ heading: null, paragraphs: view.paragraphs || [], bullets: view.bullets || [] }]
  return (
    <div className="plain-summary">
      {sections.map((sec, si) => (
        <div key={`s${si}`} className="plain-summary-section">
          {sec.heading && <H className="plain-summary-h">{sec.heading}</H>}
          {sec.paragraphs.map((p, i) => <p key={`p${i}`} className="plain-summary-p">{p}</p>)}
          {sec.bullets.length > 0 && (
            <ul className="plain-summary-list">
              {sec.bullets.map((b, i) => <li key={`b${i}`}>{b}</li>)}
            </ul>
          )}
        </div>
      ))}
    </div>
  )
}
