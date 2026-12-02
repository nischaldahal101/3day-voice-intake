// Shared "Fill estimate" card (E6 carts, O2 Onyx vendor documents): the same server record
// (`fill`, fill_panel.view) and the same bounded wait for the worker (useEstimateFill). Moved
// from CartDetail.jsx unchanged except: the intro text, `needsCustomer`, the warning above
// Apply (O2: a job name that doesn't match the customer) and an optional note under the buttons.
import { useCallback, useEffect, useRef, useState } from 'react'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, applyPrompt, autoFillWait, costChangeText, estimateLabel, fillStateLabel, fillWait, fillWaitStep,
  fixByHandText, flagTexts, lineLabel, lineOptions, productLabel, typeGuessText, undoPrompt, waitKey,
} from '../lib/carts.js'
import { CheckCircle2, RefreshCw, RotateCw, Undo2 } from 'lucide-react'
import { Btn } from './ui.jsx'

const POLL_MS = 3000

function Field({ label, value }) {
  return (
    <div className="admin-field">
      <dt>{label}</dt>
      <dd>{value}</dd>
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

// O3 UI: stacked old / new (old muted + struck through) instead of an inline "→".
function OldNew({ old, next }) {
  return (
    <span className="fill-oldnew">
      <span className="fill-old">{old}</span>
      <span className="fill-new">{next}</span>
    </span>
  )
}

// warning = amber (check first, never blocks); blocked = red (Apply is refused).
export function FillCard({ d, busy, note, choices, setChoice, onCheck, onChoose, onApply, onUndo, onRefresh,
  needsCustomer = false, intro = null, warning = null, blocked = null, applyNote = null }) {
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
    <div className="admin-card fill-card">
      <div className="card-head">
        <h3 className="admin-card-title">
          Fill estimate
          <span className={`pill fp-list fp-list-${cssToken(f.state) || 'not_filled'}`}>
            {fillStateLabel(f.state)}
          </span>
        </h3>
        <div className="card-actions">
          {f.can_check && (
            <Btn icon={RotateCw} className="btn btn-tertiary" disabled={working} onClick={onCheck}>Check again</Btn>
          )}
          <Btn icon={RefreshCw} className="btn btn-tertiary" onClick={onRefresh}>Refresh</Btn>
        </div>
      </div>
      {needsCustomer ? (
        <p className="admin-note">Link a customer first. Then the app finds the customer&rsquo;s estimate.</p>
      ) : (
        <p className="admin-note">{intro}</p>
      )}
      {f.estimate && (
        <p className="fill-estimate"><span className="fill-estimate-label">Estimate</span> {estimateLabel(f.estimate)}</p>
      )}
      {f.updated_at && <p className="admin-note">Last check: {fmtDateTime(f.updated_at)}{f.mode ? ` (${str(f.mode)})` : ''}</p>}
      {working && <p className="admin-note">Working on it…</p>}
      {text && (
        <div className={attention ? 'admin-alert' : 'admin-note'} role={attention ? 'alert' : undefined}>{text}</div>
      )}
      {str(f.notice) && <div className="admin-warn">{str(f.notice)}</div>}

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
                    {m.description_changes
                      ? <OldNew old={<Desc text={m.old_description} />} next={<Desc text={m.new_description} />} />
                      : <><Desc text={m.old_description} /> <span className="admin-note">(no change)</span></>}
                  </td>
                  <td data-label="My price" className="num">
                    {m.cost_changes
                      ? <OldNew old={costChangeText(m.old_unit_cost, m.old_unit_cost, false)}
                          next={costChangeText(m.new_unit_cost, m.new_unit_cost, false)} />
                      : costChangeText(m.old_unit_cost, m.new_unit_cost, false)}
                  </td>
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

      {blocked && (
        <div className="admin-alert" role="alert">{blocked}</div>
      )}
      {warning && (
        <div className="admin-warn"><strong>Check first:</strong> {warning}</div>
      )}
      {(f.can_apply || f.can_undo) && (
        <div className="doc-cust-actions">
          {f.can_apply && (
            <Btn icon={CheckCircle2} className="btn btn-primary" disabled={working || (changes.length === 0 && picked === 0)}
              onClick={() => onApply(changes.length + picked)}>
              {working ? 'Working…' : 'Apply to estimate'}
            </Btn>
          )}
          {f.can_undo && (
            <Btn icon={Undo2} className="btn btn-secondary" disabled={working} onClick={onUndo}>Undo</Btn>
          )}
        </div>
      )}
      {applyNote && (f.can_apply || f.can_undo) && <p className="admin-note">{applyNote}</p>}
      {note && <p className="admin-note">{note}</p>}
    </div>
  )
}


// The estimate fill part of "Details for troubleshooting" (exact requests / responses).
export function FillDetails({ fill }) {
  const f = isObj(fill) ? fill : {}
  const last = isObj(f.last) ? f.last : {}
  return (
    <>
      <h3 className="admin-card-title">Estimate fill</h3>
      <dl className="admin-fields">
        <Field label="Estimate id" value={isObj(f.estimate) && f.estimate.id ? String(f.estimate.id) : DASH} />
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
    </>
  )
}

// The fill buttons + the bounded wait for the worker (moved from CartDetail.jsx, same rules):
// reload every 3 s (max ~2 min) after a fill button, while a fill job is queued/running, and
// when a preview is expected (autoFillWait: a linked cart / a fill_eligible document with no
// record yet; F-110). Done when the record's updated_at changes and it is no longer busy. ONE
// budget per record (F-112): every key any wait saw is remembered, an automatic wait never
// restarts for it; `load` must drop responses older than one already shown. Every reload, ok
// or failed, schedules the next poll (F-113); failures are bounded by fillWaitStep.
// api = {check(), choose(id), apply(choices, fill), undo(fill)}.
export function useEstimateFill(d, setD, load, api) {
  const [sending, setSending] = useState(false)
  const [sendNote, setSendNote] = useState(null)
  const [choices, setChoices] = useState({})
  const [waitTick, setWaitTick] = useState(0)
  const sendWait = useRef(null)
  const autoWaited = useRef(new Set())
  const mounted = useRef(true)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const startWait = useCallback((w) => {
    autoWaited.current.add(w.key)
    sendWait.current = w
  }, [])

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
      if (!failed && !data) {                // a stale response the screen dropped: poll again
        setWaitTick((n) => n + 1)
        return
      }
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
  }, [d, waitTick, load, startWait])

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

  const onCheck = () => { setChoices({}); runFill(() => api.check()) }
  const onChoose = (estimateId) => { setChoices({}); runFill(() => api.choose(estimateId)) }
  const onApply = (count) => {
    if (!window.confirm(applyPrompt(isObj(d.fill) ? d.fill.estimate : null, count))) return
    const picked = Object.fromEntries(Object.entries(choices).filter(([, v]) => v))
    const shown = isObj(d.fill) ? d.fill : null       // the preview the user just confirmed
    runFill(() => api.apply(picked, shown)).then(() => { if (mounted.current) setChoices({}) })
  }
  const onUndo = () => {
    const shown = isObj(d.fill) ? d.fill : null
    if (!window.confirm(undoPrompt(shown ? shown.applied : null))) return
    runFill(() => api.undo(shown))
  }
  const setChoice = (ref, value) => setChoices((c) => ({ ...c, [ref]: value }))
  const onRefresh = () => {
    load().catch((e) => { if (mounted.current) setSendNote((e && e.message) || String(e)) })
  }
  return {
    busy: sending, note: sendNote, choices, setChoice, onCheck, onChoose, onApply, onUndo, onRefresh,
    startWait, isWaiting: () => sendWait.current !== null,
  }
}
