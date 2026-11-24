import { useCallback, useEffect, useRef, useState } from 'react'
import {
  applyCartFill, chooseCartEstimate, deleteCart, fetchCart, linkCartCustomer, requestCartFillCheck,
  retryCartMatch, undoCartFill,
} from '../lib/api.js'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, applyPrompt, autoFillWait, cartBadge, cartMoney, costChangeText, deleteCartPrompt, estimateLabel, fixByHandText,
  expiryText, fillStateLabel, fillWait, fillWaitStep, flagTexts, fpStateLabel, groupByRoom, itemTitle,
  itemTypeView, lineLabel, lineOptions, lineTotal, matchPending, matchText, productLabel, qtyText, safeLink,
  typeGuessText, undoPrompt, waitKey,
} from '../lib/carts.js'
import CustomerPicker from './CustomerPicker.jsx'

const POLL_MS = 3000
const MAX_POLLS = 40 // ~2 min while the automatic match runs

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
      {d.can_link && (
        <button className="btn btn-secondary" disabled={busy} onClick={onPick}>
          {linked ? 'Change customer' : 'Link customer'}
        </button>
      )}
      {d.can_match && (
        <button className="btn btn-tertiary" disabled={busy || pending} onClick={onRetry}>
          {pending ? 'Matching…' : 'Try matching again'}
        </button>
      )}
      {d.relink_note && <p className="admin-note">{str(d.relink_note)}</p>}
      {note && <p className="admin-note is-error">{note}</p>}
    </div>
  )
}

function cssToken(s) {
  return String(s || '').replace(/[^a-z_]/g, '')
}

// E6: fill the customer's EXISTING estimate (Mike's template) from this cart. The worker makes
// a read-only preview after every link; Apply changes only the line text and "my price".
function Desc({ text }) {
  const t = str(text)
  return t ? <span className="fill-desc">{t}</span> : <span className="fill-desc is-empty">(empty)</span>
}

// E6b: a product with the AI's type guess next to it.
function ProductName({ p }) {
  const guess = typeGuessText(p)
  const known = isObj(p) && typeof p.item_type === 'string' && p.item_type.trim()
  return (
    <>
      {productLabel(p)}{' '}
      <span className={known ? 'admin-note fill-type' : 'cart-type-flag fill-type'}>{guess}</span>
    </>
  )
}

function FillCard({ d, busy, note, choices, setChoice, onCheck, onChoose, onApply, onUndo, onRefresh }) {
  const f = isObj(d.fill) ? d.fill : {}
  const plan = isObj(f.plan) ? f.plan : null
  const matched = plan && Array.isArray(plan.matched) ? plan.matched.filter(isObj) : []
  // F-135: a preview stored before E6b has no plan.lines; the server refuses moves/skips on it.
  const canMove = !!(plan && Array.isArray(plan.lines))
  const ambiguous = plan && Array.isArray(plan.ambiguous) ? plan.ambiguous.filter(isObj) : []
  const missing = plan && Array.isArray(plan.not_on_estimate) ? plan.not_on_estimate.filter(isObj) : []
  const skipped = plan && Array.isArray(plan.skipped) ? plan.skipped.filter(isObj) : []
  const candidates = Array.isArray(f.candidates) ? f.candidates.filter(isObj) : []
  const [pick, setPick] = useState('')
  const applied = isObj(f.applied) ? f.applied : null
  const attention = f.state === 'attention'
  const text = str(f.problem) || str(f.error) || str(f.message)
  const refOf = (m) => (isObj(m.product) ? str(m.product.ref) : '')
  // E6b: a matched row the user moved or skipped is a pick; its planned change no longer counts.
  const changes = matched.filter((m) => m.changes && !(choices && choices[refOf(m)]))
  const picked = Object.values(choices || {}).filter((v) => v && v !== 'skip').length
  const working = f.busy || busy
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">
        Fill estimate
        <span className={`pill fp-list fp-list-${cssToken(f.state) || 'not_filled'}`}>
          {fillStateLabel(f.state)}
        </span>
      </h3>
      {d.status === 'needs_customer' ? (
        <p className="admin-note">Link a customer first. Then the app finds the customer&rsquo;s estimate.</p>
      ) : (
        <p className="admin-note">
          Fills in your estimate in FieldPulse from this cart: the line text (brand, model, color) and your
          cost (&ldquo;my price&rdquo;). It never changes the customer price, quantities or the total, and never
          adds lines. Nothing changes until you press Apply.
        </p>
      )}
      {f.estimate && (
        <dl className="admin-fields">
          <Field label="Estimate" value={estimateLabel(f.estimate)} />
          <Field label="Estimate id" value={f.estimate.id ? String(f.estimate.id) : DASH} />
        </dl>
      )}
      {f.updated_at && <p className="admin-note">Last check: {fmtDateTime(f.updated_at)}{f.mode ? ` (${str(f.mode)})` : ''}</p>}
      {working && <p className="admin-note">Working on it…</p>}
      {text && (
        <div className={attention ? 'admin-alert' : 'admin-note'} role={attention ? 'alert' : undefined}>{text}</div>
      )}

      {f.can_choose && candidates.length > 0 && (
        <div className="fill-choose">
          <label className="admin-note" htmlFor="fill-estimate"><strong>Which estimate?</strong></label>
          <select id="fill-estimate" value={pick} onChange={(e) => setPick(e.target.value)} disabled={working}>
            <option value="">Pick an estimate…</option>
            {candidates.map((c) => (
              <option key={c.id} value={String(c.id)}>
                {estimateLabel(c)}{c.created_at ? ` - made ${fmtDateTime(c.created_at) || str(c.created_at)}` : ''}
              </option>
            ))}
          </select>
          <button className="btn btn-secondary" disabled={working || !pick} onClick={() => onChoose(Number(pick))}>
            Use this estimate
          </button>
        </div>
      )}

      {matched.length > 0 && f.can_apply && !canMove && (
        <p className="admin-note">To move or skip a matched line, press Check again first.</p>
      )}
      {matched.length > 0 && (
        <div className="doc-lines-wrap">
          <table className="doc-lines">
            <thead>
              <tr><th>Estimate line</th><th>Product</th><th>Line text</th><th className="num">My price</th><th>Notes</th></tr>
            </thead>
            <tbody>
              {matched.map((m) => {
                const ref = refOf(m)
                const { suggested, others } = lineOptions(plan, { candidates: [m] })
                const pick = (choices && choices[ref]) || ''
                return (
                <tr key={m.key}>
                  <td data-label="Estimate line">
                    {f.can_apply && ref && canMove ? (
                      <>
                        <select aria-label={`Line for ${productLabel(m.product)}`} value={pick || m.key}
                          disabled={working} onChange={(e) => setChoice(ref, e.target.value === m.key ? '' : e.target.value)}>
                          <optgroup label="Matched line">
                            {suggested.map((c) => <option key={c.key} value={c.key}>{lineLabel(c)}</option>)}
                          </optgroup>
                          {others.length > 0 && (
                            <optgroup label="Other lines">
                              {others.map((c) => <option key={c.key} value={c.key}>{lineLabel(c)}</option>)}
                            </optgroup>
                          )}
                          <option value="skip">Skip this product</option>
                        </select>
                        {pick && (
                          <span className="admin-note"> {pick === 'skip' ? 'Will be left out.'
                            : 'Moved: it fills the picked line the same way when you press Apply; its old line stays as it is.'}</span>
                        )}
                      </>
                    ) : lineLabel(m)}
                  </td>
                  <td data-label="Product"><ProductName p={m.product} /></td>
                  <td data-label="Line text">
                    {m.description_changes ? <><Desc text={m.old_description} /> <span className="fill-arrow">→</span> <Desc text={m.new_description} /></>
                      : <><Desc text={m.old_description} /> (no change)</>}
                  </td>
                  <td data-label="My price" className="num">{costChangeText(m.old_unit_cost, m.new_unit_cost, m.cost_changes)}</td>
                  <td data-label="Notes">
                    {flagTexts(m.flags).map((t, i) => <span key={i} className="cart-type-flag fill-flag">{t}</span>)}
                    {!m.changes && !flagTexts(m.flags).length ? 'No change' : null}
                  </td>
                </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {ambiguous.length > 0 && (
        <div className="fill-ambiguous">
          <p className="admin-note"><strong>Which line?</strong> The app isn&rsquo;t sure where these products go.
            Pick any line of the estimate (suggested lines first), or leave it on Skip. Products on Skip are left out.</p>
          {ambiguous.map((a) => {
            const ref = isObj(a.product) ? str(a.product.ref) : ''
            const { suggested, others } = lineOptions(plan, a)
            return (
              <div key={ref} className="fill-choice">
                <label htmlFor={`fill-${ref}`}><ProductName p={a.product} /></label>
                <select id={`fill-${ref}`} value={(choices && choices[ref]) || ''} disabled={working || !f.can_apply}
                  onChange={(e) => setChoice(ref, e.target.value)}>
                  <option value="">Skip (not picked)</option>
                  {suggested.length > 0 && (
                    <optgroup label="Suggested">
                      {suggested.map((c) => <option key={c.key} value={c.key}>{lineLabel(c)}</option>)}
                    </optgroup>
                  )}
                  {others.length > 0 && (
                    <optgroup label={suggested.length > 0 ? 'Other lines' : 'All lines'}>
                      {others.map((c) => <option key={c.key} value={c.key}>{lineLabel(c)}</option>)}
                    </optgroup>
                  )}
                  <option value="skip">Skip this product</option>
                </select>
                {str(a.reason) && <span className="admin-note"> {str(a.reason)}</span>}
              </div>
            )
          })}
        </div>
      )}

      {missing.length > 0 && (
        <div>
          <p className="admin-note"><strong>Not on the estimate</strong> (never added; add a line in FieldPulse by hand if needed):</p>
          <ul className="doc-checks">
            {missing.map((n, i) => (
              <li key={i} className="doc-check doc-check-warn"><ProductName p={n.product} />: {str(n.reason) || 'No matching line.'}</li>
            ))}
          </ul>
        </div>
      )}
      {skipped.length > 0 && (
        <p className="admin-note">Skipped: {skipped.map((n) => productLabel(n.product)).join(', ')}</p>
      )}

      {applied && f.verified === true && f.state === 'applied' && (
        <p className="admin-note">
          <strong>Applied</strong>{applied.at ? ` ${fmtDateTime(applied.at)}` : ''}. Total checked: unchanged.
          {applied.as_planned === false ? ' Some text or costs look different in FieldPulse: check the estimate.' : ''}
        </p>
      )}

      {f.fix_by_hand === true && applied && (
        <div>
          <p className="admin-note">
            <strong>Fix it by hand in FieldPulse.</strong> {fixByHandText(applied)}
          </p>
          {Array.isArray(applied.saved_lines) && applied.saved_lines.filter(isObj).length > 0 ? (
            <div className="doc-lines-wrap">
              <table className="doc-lines">
                <thead><tr><th>Estimate line</th><th>Line text</th><th className="num">My price</th></tr></thead>
                <tbody>
                  {applied.saved_lines.filter(isObj).map((s, i) => (
                    <tr key={i}>
                      <td data-label="Estimate line">{lineLabel(s)}</td>
                      <td data-label="Line text"><Desc text={s.description} /></td>
                      <td data-label="My price" className="num">{costChangeText(s.unit_cost, s.unit_cost, false)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="admin-note">The full saved copy is in Details for troubleshooting (saved copy id).</p>
          )}
        </div>
      )}

      <div className="doc-cust-actions">
        {f.can_apply && (
          <button className="btn btn-primary" disabled={working || (changes.length === 0 && picked === 0)}
            onClick={() => onApply(changes.length + picked)}>
            {working ? 'Working…' : 'Apply to estimate'}
          </button>
        )}
        {f.can_undo && (
          <button className="btn btn-secondary" disabled={working} onClick={onUndo}>Undo</button>
        )}
        {f.can_check && (
          <button className="btn btn-tertiary" disabled={working} onClick={onCheck}>Check again</button>
        )}
        <button className="btn btn-tertiary" onClick={onRefresh}>Refresh</button>
      </div>
      {note && <p className="admin-note">{note}</p>}
    </div>
  )
}

function Troubleshooting({ fill, fp }) {
  const f = isObj(fill) ? fill : {}
  const last = isObj(f.last) ? f.last : {}
  const old = isObj(fp) ? fp : null
  return (
    <details className="admin-trouble">
      <summary>Details for troubleshooting</summary>
      <div className="admin-card">
        <h3 className="admin-card-title">Estimate fill</h3>
        <dl className="admin-fields">
          <Field label="State" value={str(f.raw_state) || DASH} />
          <Field label="Mode" value={str(f.mode) || DASH} />
          <Field label="Saved copy id" value={isObj(f.applied) && f.applied.snapshot_id ? String(f.applied.snapshot_id) : DASH} />
        </dl>
        {[['request', 'Last request'], ['response', 'Last response'], ['diffs', 'What changed unexpectedly'],
          ['restore_request', 'Restore request'], ['restore_response', 'Restore response']].map(([k, label]) => (
          last[k] ? (
            <details className="admin-raw" key={k}>
              <summary>{label}</summary>
              <pre>{JSON.stringify(last[k], null, 2)}</pre>
            </details>
          ) : null
        ))}
        <details className="admin-raw">
          <summary>Recent actions</summary>
          <pre>{Array.isArray(f.history) && f.history.length ? JSON.stringify(f.history, null, 2) : DASH}</pre>
        </details>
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
  if (!groups.length) {
    return (
      <div className="admin-card">
        <h3 className="admin-card-title">Items</h3>
        <p className="admin-note">No items could be read from this email.</p>
      </div>
    )
  }
  return groups.map((g) => (
    <div className="admin-card" key={g.room}>
      <h3 className="admin-card-title">{g.room} ({g.items.length})</h3>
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
  ))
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
  const [sending, setSending] = useState(false) // a fill button was pressed, waiting for the worker
  const [sendNote, setSendNote] = useState(null)
  const [choices, setChoices] = useState({})    // "Which line?" picks: {product ref: line key | "skip"}
  const [waitTick, setWaitTick] = useState(0)   // one per wait reload (ok or failed): next poll
  const sendWait = useRef(null)          // {since, polls, errors, auto, key} while waiting
  const autoWaited = useRef(new Set())   // every record key any wait saw (F-112)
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

  // Wait for the worker (reload every 3 s, max ~2 min) after a fill button, after a link (it
  // queues the automatic preview), while a fill job is queued/running, and when a linked cart
  // has no fill record yet (its preview is still to come; F-110). Done when the record's updated_at
  // changes and it is no longer busy. ONE budget per record (F-112): every key any wait saw
  // is remembered (a Set), an automatic wait never restarts for it, and an older
  // overlapping response never replaces newer data (load). Every reload, ok or failed, bumps
  // waitTick so the next poll is always scheduled (F-113); failures are bounded by fillWaitStep.
  useEffect(() => {
    if (!d) return undefined
    if (!sendWait.current) {
      const w = autoFillWait(d, autoWaited.current)
      if (w) startWait(w)
    }
    if (!sendWait.current) return undefined
    const t = setTimeout(async () => {
      let data = null
      let failed = null
      try {
        data = await load()
      } catch (e) {
        failed = e || new Error('Request failed')
      }
      if (!mounted.current) return
      const cur = sendWait.current
      if (!cur) return
      if (!failed) autoWaited.current.add(waitKey(data))
      const step = fillWaitStep(cur, data, failed)
      cur.polls = step.polls
      cur.errors = step.errors
      if (step.done) {
        sendWait.current = null
        if (!cur.auto) setSending(false)
        if (!cur.auto || step.note) setSendNote(step.note)
      }
      setWaitTick((n) => n + 1)
    }, POLL_MS)
    return () => clearTimeout(t)
  }, [d, waitTick, load])

  function startWait(w) {
    autoWaited.current.add(w.key)
    sendWait.current = w
  }

  // Every fill button: queue the worker (202), then the same bounded wait until the record changes.
  const runFill = async (request) => {
    if (!d) return
    setSending(true)
    setSendNote('Queued. Waiting for the worker…')
    try {
      await request()
      if (!mounted.current) return
      startWait(fillWait(d))
      setD({ ...d })                       // start the wait loop
    } catch (e) {
      if (!mounted.current) return
      setSending(false)
      setSendNote((e && e.message) || String(e))
    }
  }

  const onCheck = () => { setChoices({}); runFill(() => requestCartFillCheck(cartId)) }
  const onChoose = (estimateId) => { setChoices({}); runFill(() => chooseCartEstimate(cartId, estimateId)) }
  const onApply = (count) => {
    if (!window.confirm(applyPrompt(isObj(d.fill) ? d.fill.estimate : null, count))) return
    const picked = Object.fromEntries(Object.entries(choices).filter(([, v]) => v))
    const shown = isObj(d.fill) ? d.fill : null       // the preview the user just confirmed
    runFill(() => applyCartFill(cartId, picked, shown)).then(() => { if (mounted.current) setChoices({}) })
  }
  const onUndo = () => {
    const shown = isObj(d.fill) ? d.fill : null
    if (!window.confirm(undoPrompt(shown ? shown.applied : null))) return
    runFill(() => undoCartFill(cartId, shown))
  }
  const setChoice = (ref, value) => setChoices((c) => ({ ...c, [ref]: value }))

  const onRefresh = () => {
    load().catch((e) => { if (mounted.current) setSendNote((e && e.message) || String(e)) })
  }

  const onPicked = async (c) => {
    setPicking(false)
    if (!c || c.id === undefined || c.id === null) return
    setBusy(true)
    setLinkNote(null)
    try {
      const data = await linkCartCustomer(cartId, c.id)
      if (!mounted.current) return
      // The link queued the automatic preview: wait for its record (unless a wait is running).
      if (data && data.status === 'linked' && !sendWait.current) {
        startWait(fillWait(data, true))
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
      <header className="topbar">
        <button className="topbar-back" onClick={onBack} aria-label="Back">←</button>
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
            <button className="btn btn-secondary" onClick={() => {
              setError(null)
              load().catch((e) => setError((e && e.message) || String(e)))
            }}>Retry</button>
            <button className="btn btn-tertiary" onClick={onBack}>Back to list</button>
          </div>
        )}
        {!error && !d && <div className="state loading">Loading…</div>}
        {!error && d && (
          <div className="admin-detail">
            <div className="admin-col">
              <Header d={d} />
              <CustomerCard d={d} busy={busy || deleting} note={linkNote}
                onPick={() => { setLinkNote(null); setPicking(true) }} onRetry={onRetryMatch} />
            </div>
            <div className="admin-col">
              <FillCard d={d} busy={sending} note={sendNote} choices={choices} setChoice={setChoice}
                onCheck={onCheck} onChoose={onChoose} onApply={onApply} onUndo={onUndo} onRefresh={onRefresh} />
              <Warnings warnings={d.warnings} />
            </div>
            <div className="admin-col admin-col-full">
              <Rooms items={isObj(d.cart) ? d.cart.items : []}
                     typesInfo={isObj(d.cart) && isObj(d.cart.item_types) ? d.cart.item_types : null} />
              <Troubleshooting fill={d.fill} fp={d.fieldpulse} />
              <div className="admin-card admin-delete">
                <h3 className="admin-card-title">Delete</h3>
                <p className="admin-note">Removes this cart (and the email it came from) from this app.</p>
                {/* F-132: the server refuses (409) while a fill runs or a write is unconfirmed */}
                <button className="btn btn-danger" disabled={deleting || deleteBlocked !== ''} onClick={onDelete}>
                  {deleting ? 'Deleting…' : 'Delete cart'}
                </button>
                {deleteBlocked && !deleteNote && <p className="admin-note">{deleteBlocked}</p>}
                {deleteNote && <p className="admin-note is-error">{deleteNote}</p>}
              </div>
              <button className="btn btn-tertiary" onClick={onBack}>Back to list</button>
            </div>
          </div>
        )}
      </div>
    </section>
  )
}
