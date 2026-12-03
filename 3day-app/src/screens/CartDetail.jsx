import { useCallback, useEffect, useRef, useState } from 'react'
import {
  applyCartFill, chooseCartEstimate, deleteCart, fetchCart, linkCartCustomer, requestCartFillCheck,
  retryCartMatch, undoCartFill,
} from '../lib/api.js'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, cartBadge, cartMoney, deleteCartPrompt, expiryText, fillWait, fpStateLabel, groupByRoom, itemTitle,
  itemTypeView, lineTotal, matchPending, matchText, qtyText, safeLink,
} from '../lib/carts.js'
import CustomerPicker from './CustomerPicker.jsx'
import { FillCard, FillDetails, useEstimateFill } from './FillEstimate.jsx'
import { ArrowLeft, Link2, RotateCw, Trash2 } from 'lucide-react'
import { BackButton, Btn, Section } from './ui.jsx'

const POLL_MS = 3000
const MAX_POLLS = 40 // ~2 min while the automatic match runs
const CART_INTRO = 'Fills in your estimate in FieldPulse from this cart: the line text (brand, model, color) and ' +
  'your cost (\u201cmy price\u201d). It never changes the customer price, quantities or the total, and never ' +
  'adds lines. Nothing changes until you press Apply.'

function Field({ label, value }) {
  return (
    <div className="admin-field">
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  )
}

function Header({ d }) {
  const c = isObj(d.cart) ? d.cart : {}
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">
        Cart
        <span className={`pill cart-status cart-status-${String(d.status || '').replace(/[^a-z_]/g, '') || 'unknown'}`}>
          {cartBadge(d.status, isObj(d.customer) ? d.customer.display_name : null)}
        </span>
      </h3>
      <dl className="admin-fields">
        <Field label="Project" value={str(d.project_name) || DASH} />
        <Field label="Pricing expires" value={expiryText(c.pricing_expires)} />
        <Field label="Subtotal" value={cartMoney(c.subtotal)} />
        <Field label="Received" value={fmtDateTime(d.received_at) || DASH} />
      </dl>
      {d.ok === false && (
        <p className="admin-note is-error">
          This cart couldn&rsquo;t be read completely. Check it before it is sent.
        </p>
      )}
    </div>
  )
}

// E3: which FieldPulse customer this cart belongs to, why, and Link / Change / Try again.
function CustomerCard({ d, busy, note, onPick, onRetry }) {
  const c = isObj(d.customer) ? d.customer : null
  const linked = d.status === 'linked' && c
  const text = matchText(d)
  const pending = matchPending(d)
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">FieldPulse customer</h3>
      {linked ? (
        <dl className="admin-fields">
          <Field label="Customer" value={str(c.display_name) || DASH} />
          <Field label="Phone" value={str(c.phone) || DASH} />
          <Field label="Address" value={str(c.address) || DASH} />
          <Field label="Linked" value={d.match === 'auto' ? 'Automatically, by name' : 'By hand'} />
        </dl>
      ) : (
        <p className="admin-note"><strong>Needs customer.</strong> Nothing is sent to FieldPulse until this
          cart is linked.</p>
      )}
      {text && <p className={d.match_state === 'error' ? 'admin-note is-error' : 'admin-note'}>{text}</p>}
      {(d.can_link || d.can_match) && (
        <div className="doc-cust-actions">
          {d.can_link && (
            <Btn icon={Link2} className="btn btn-secondary" disabled={busy} onClick={onPick}>
              {linked ? 'Change customer' : 'Link customer'}
            </Btn>
          )}
          {d.can_match && (
            <Btn icon={RotateCw} className="btn btn-tertiary" disabled={busy || pending} onClick={onRetry}>
              {pending ? 'Matching…' : 'Try matching again'}
            </Btn>
          )}
        </div>
      )}
      {d.relink_note && <p className="admin-note">{str(d.relink_note)}</p>}
      {note && <p className="admin-note is-error">{note}</p>}
    </div>
  )
}

function Troubleshooting({ fill, fp }) {
  const old = isObj(fp) ? fp : null
  return (
    <details className="admin-trouble">
      <summary>Details for troubleshooting</summary>
      <div className="admin-card">
        <FillDetails fill={fill} />
        {old && (
          <details className="admin-raw">
            <summary>Earlier version: new draft estimate + material list ({fpStateLabel(old.state)})</summary>
            <pre>{JSON.stringify({ message: old.message, estimate_id: old.estimate_id, list_id: old.list_id,
              mode: old.mode, at: old.updated_at, steps: old.steps, history: old.history }, null, 2)}</pre>
          </details>
        )}
      </div>
    </details>
  )
}

function Warnings({ warnings }) {
  const list = Array.isArray(warnings) ? warnings.filter((w) => typeof w === 'string' && w.trim()) : []
  if (!list.length) return null
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">Check before using ({list.length})</h3>
      <ul className="doc-checks">
        {list.map((w, i) => (
          <li key={i} className="doc-check doc-check-warn">{w}</li>
        ))}
      </ul>
    </div>
  )
}

function Rooms({ items, typesInfo }) {
  const groups = groupByRoom(items)
  // C1b: ONE folding "Items" section (open by default); each room is a sub-heading in it.
  if (!groups.length) {
    return (
      <Section title="Items">
        <p className="admin-note">No items could be read from this email.</p>
      </Section>
    )
  }
  const total = groups.reduce((n, g) => n + g.items.length, 0)
  return (
    <Section title={`Items (${total})`}>
      {groups.map((g) => (
    <div className="cart-room" key={g.room}>
      <h4 className="doc-section-title">{g.room} ({g.items.length})</h4>
      <div className="doc-lines-wrap">
        <table className="doc-lines">
          <thead>
            <tr>
              <th>Item</th><th>Type</th><th>Finish</th><th className="num">Qty</th>
              <th className="num">Unit price</th><th className="num">Line total</th><th>Link</th>
            </tr>
          </thead>
          <tbody>
            {g.items.map((it, i) => {
              const href = safeLink(it.product_url)
              const type = itemTypeView(it, typesInfo)
              return (
                <tr key={i}>
                  <td data-label="Item">{itemTitle(it)}</td>
                  <td data-label="Type">
                    {type.flag ? <span className="cart-type-flag">{type.text}</span> : type.text}
                  </td>
                  <td data-label="Finish">{str(it.finish) || DASH}</td>
                  <td data-label="Qty" className="num">{qtyText(it.quantity)}</td>
                  <td data-label="Unit price" className="num">{cartMoney(it.unit_price)}</td>
                  <td data-label="Line total" className="num">{lineTotal(it.quantity, it.unit_price)}</td>
                  <td data-label="Link">
                    {href ? <a href={href} target="_blank" rel="noopener noreferrer">View</a> : DASH}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
      ))}
    </Section>
  )
}

// The cart page below the top bar (exported so it can be rendered with fixture data).
export function CartDetailBody({ d, fill, busy, deleting, linkNote, onPick, onRetryMatch, deleteBlocked, deleteNote,
  onDelete, onBack }) {
  // One column like the vendor customer page (O3 UI): Cart + customer side by side on desktop
  // (stacked on a phone), then the Fill estimate card full width, warnings, items, troubleshooting.
  return (
    <div className="doc-cust-page cart-page">
      <div className="cart-top">
        <Header d={d} />
        <CustomerCard d={d} busy={busy || deleting} note={linkNote} onPick={onPick} onRetry={onRetryMatch} />
      </div>
      <FillCard d={d} busy={fill.busy} note={fill.note} choices={fill.choices} setChoice={fill.setChoice}
        onCheck={fill.onCheck} onChoose={fill.onChoose} onApply={fill.onApply} onUndo={fill.onUndo}
        onRefresh={fill.onRefresh} needsCustomer={d.status === 'needs_customer'} intro={CART_INTRO} />
      <Warnings warnings={d.warnings} />
      <Rooms items={isObj(d.cart) ? d.cart.items : []}
             typesInfo={isObj(d.cart) && isObj(d.cart.item_types) ? d.cart.item_types : null} />
      <Troubleshooting fill={d.fill} fp={d.fieldpulse} />
      <div className="admin-card admin-delete">
        <h3 className="admin-card-title">Delete</h3>
        <p className="admin-note">Removes this cart (and the email it came from) from this app.</p>
        {/* F-132: the server refuses (409) while a fill runs or a write is unconfirmed */}
        <Btn icon={Trash2} className="btn btn-danger" disabled={deleting || deleteBlocked !== ''} onClick={onDelete}>
          {deleting ? 'Deleting…' : 'Delete cart'}
        </Btn>
        {deleteBlocked && !deleteNote && <p className="admin-note">{deleteBlocked}</p>}
        {deleteNote && <p className="admin-note is-error">{deleteNote}</p>}
      </div>
      <Btn icon={ArrowLeft} className="btn btn-tertiary cart-back" onClick={onBack}>Back to list</Btn>
    </div>
  )
}

// One Ferguson cart: project, expiry, subtotal, FieldPulse customer (E3: link / change /
// try matching again), E6 "Fill estimate" card (target estimate or chooser, planned changes,
// "Which line?", not on the estimate, Apply / Undo / Check again), warnings, items by room,
// folded troubleshooting (exact requests/responses, the old E4 record), Delete.
export default function CartDetail({ cartId, onBack, onDeleted }) {
  const [d, setD] = useState(null)
  const [error, setError] = useState(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteNote, setDeleteNote] = useState(null)
  const [picking, setPicking] = useState(false)
  const [busy, setBusy] = useState(false)       // linking or asking for a new match
  const [linkNote, setLinkNote] = useState(null)
  const [polls, setPolls] = useState(0)
  const reqSeq = useRef(0)               // F-112: order of fetchCart calls ...
  const appliedSeq = useRef(0)           // ... and the newest one shown
  const mounted = useRef(true)

  // A response older than one already shown is never applied (a slow Refresh can't bring
  // back an old record and restart a wait for it).
  const load = useCallback(async () => {
    const seq = ++reqSeq.current
    const data = await fetchCart(cartId)
    if (mounted.current && seq > appliedSeq.current) {
      appliedSeq.current = seq
      setD(data)
    }
    return data
  }, [cartId])

  useEffect(() => {
    mounted.current = true
    setD(null)
    setError(null)
    load().catch((e) => { if (mounted.current) setError((e && e.message) || String(e)) })
    return () => { mounted.current = false }
  }, [load])

  // While the automatic match runs, reload every 3 s (max ~2 min).
  useEffect(() => {
    if (!matchPending(d) || polls >= MAX_POLLS) return undefined
    const t = setTimeout(() => {
      setPolls((n) => n + 1)
      load().catch(() => { /* the next manual Refresh/Retry shows errors */ })
    }, POLL_MS)
    return () => clearTimeout(t)
  }, [d, polls, load])

  // The fill buttons + the bounded wait for the worker (shared with Onyx documents, O2).
  const fill = useEstimateFill(d, setD, load, {
    check: () => requestCartFillCheck(cartId),
    choose: (estimateId) => chooseCartEstimate(cartId, estimateId),
    apply: (picked, shown) => applyCartFill(cartId, picked, shown),
    undo: (shown) => undoCartFill(cartId, shown),
  })

  const onPicked = async (c) => {
    setPicking(false)
    if (!c || c.id === undefined || c.id === null) return
    setBusy(true)
    setLinkNote(null)
    try {
      const data = await linkCartCustomer(cartId, c.id)
      if (!mounted.current) return
      // The link queued the automatic preview: wait for its record (unless a wait is running).
      if (data && data.status === 'linked' && !fill.isWaiting()) {
        fill.startWait(fillWait(data, true))
      }
      setD(data)
    } catch (e) {
      if (mounted.current) setLinkNote((e && e.message) || String(e))
    } finally {
      if (mounted.current) setBusy(false)
    }
  }

  const onRetryMatch = async () => {
    setBusy(true)
    setLinkNote(null)
    try {
      await retryCartMatch(cartId)
      if (!mounted.current) return
      setPolls(0)
      await load()
    } catch (e) {
      if (mounted.current) setLinkNote((e && e.message) || String(e))
    } finally {
      if (mounted.current) setBusy(false)
    }
  }

  const deleteBlocked = d && isObj(d.fill) ? str(d.fill.delete_blocked) || '' : ''
  const onDelete = async () => {
    if (!d) return
    if (!window.confirm(deleteCartPrompt(str(d.project_name)))) return
    setDeleting(true)
    setDeleteNote(null)
    try {
      await deleteCart(cartId)
      if (mounted.current) onDeleted(cartId)
    } catch (e) {
      if (!mounted.current) return
      setDeleting(false)
      setDeleteNote((e && e.message) || String(e))
    }
  }

  if (picking) {
    // The same picker vendor documents use; back returns to this cart.
    return <CustomerPicker eyebrow="Link this cart to a customer" onBack={() => setPicking(false)}
      onSelect={onPicked} />
  }

  return (
    <section className="screen screen-admin screen-documents screen-carts">
      <header className="topbar doc-cust-top">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <span className="topbar-eyebrow">Ferguson cart</span>
          <h2 className="topbar-title">{(d && str(d.project_name)) || 'Ferguson cart'}</h2>
        </div>
      </header>
      <div className="admin-body">
        {error && (
          <div className="state error">
            <p><strong>Couldn&rsquo;t load this cart.</strong></p>
            <p className="state-detail">{error}</p>
            <Btn icon={RotateCw} className="btn btn-secondary" onClick={() => {
              setError(null)
              load().catch((e) => setError((e && e.message) || String(e)))
            }}>Retry</Btn>
            <Btn icon={ArrowLeft} className="btn btn-tertiary" onClick={onBack}>Back to list</Btn>
          </div>
        )}
        {!error && !d && <div className="state loading">Loading…</div>}
        {!error && d && (
          <CartDetailBody d={d} fill={fill} busy={busy} deleting={deleting} linkNote={linkNote}
            onPick={() => { setLinkNote(null); setPicking(true) }} onRetryMatch={onRetryMatch}
            deleteBlocked={deleteBlocked} deleteNote={deleteNote} onDelete={onDelete} onBack={onBack} />
        )}
      </div>
    </section>
  )
}
