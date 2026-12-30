// Shared "Fill estimate" card (E6 carts, O2 Onyx vendor documents): the same server record
// (`fill`, fill_panel.view) and the same bounded wait for the worker (useEstimateFill). Moved
// from CartDetail.jsx unchanged except: the intro text, `needsCustomer`, the warning above
// Apply (O2: a job name that doesn't match the customer) and an optional note under the buttons.
import { useCallback, useEffect, useRef, useState } from 'react'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, applyPrompt, autoFillWait, cartMoney, costChangeText, estimateLabel, estimateLine, fillMessageText, fillModeNote, fillNoticeText,
  addedBelow, compareRows, fillPlanWritten, fillStateLabel, fillWait, fillWaitStep, fixByHandText, flagTexts, lineLabel, lineOptions, productLabel,
  typeGuessText, undoPrompt, waitKey,
} from '../lib/carts.js'
import { CheckCircle2, RefreshCw, RotateCw, Undo2 } from 'lucide-react'
import { Btn, ItemRow, ItemRows, Section } from './ui.jsx'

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
  return <>{productLabel(p)} <TypeGuess p={p} /></>
}

// The AI's type guess on its own (a row's muted line); "Type not identified" stays amber.
function TypeGuess({ p }) {
  const known = isObj(p) && typeof p.item_type === 'string' && p.item_type.trim()
  return <span className={known ? 'fill-type' : 'cart-type-flag fill-type'}>{typeGuessText(p)}</span>
}

// F-218: every amount in the Fill card is "my price" (unit cost), never the customer price: say so.
function MyPrice({ children }) {
  return (
    <span className="fill-price">
      <span className="fill-price-cap">My price</span>
      {children}
    </span>
  )
}

// Fill card before/after (2026-12-29, replaces the stacked struck-through old / new): ONE small table per
// planned change. Columns "Now" / "After Apply"; "Before" / "After" only once the plan was really written
// (UI-25 / F-230, `applied` = carts.fillPlanWritten). First row = my price, then one row per template
// line (carts.compareRows). Changed rows: the After cell semibold on a light tint; unchanged rows muted.
// A value is shown as written; '' = "Blank" (the label with nothing after it), null = "Not there" (the line
// isn't on that side; F-227; "Removed" in the After column, UI-34); words, never a bare dash (UI-26/UI-29).
// rows = [{label, now, after, changed}]; label null = a line without a label (empty label cell).
function CompareTable({ product, rows, applied }) {
  const [now, after] = applied ? ['Before', 'After'] : ['Now', 'After Apply']
  // UI-34: a line that goes away says "Removed" in the After column; "Not there" in the Now column.
  const cell = (v, gone) => (v === null || v === undefined
    ? <span className="fill-cmp-empty">{gone}</span>
    : v === '' ? <span className="fill-cmp-empty">Blank</span> : v)
  if (!rows.length) return null
  return (
    <table className="fill-cmp">
      <caption className="visually-hidden">{now} and {after.toLowerCase()} for {product}</caption>
      <thead>
        <tr>
          <th scope="col"><span className="visually-hidden">Field</span></th>
          <th scope="col">{now}</th>
          <th scope="col">{after}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={i} className={r.changed ? 'is-changed' : 'is-same'}>
            {r.label !== null
              ? <th scope="row">{r.label}</th>
              : <td className="fill-cmp-nolabel" />}
            <td>{cell(r.now, 'Not there')}</td>
            <td className="fill-cmp-after">{cell(r.after, 'Removed')}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

// One planned change: the table, or (kept_text / no text change / text the table can't show exactly) the
// price row + plain text blocks. Every difference between the old and new text is either a table row or
// visible in the two blocks (compareRows null).
function PlannedChange({ m, applied }) {
  const product = productLabel(m.product)
  const [nowCap, afterCap] = applied ? ['Before', 'After'] : ['Now', 'After Apply']
  // F-218: "my price" = unit cost, never the customer price. No new cost (no_price flag) = unchanged.
  // null / '' = no price ("Blank"); an unreadable value is shown as sent. Both sides empty: no row (UI-28;
  // the "No price, so your cost is unchanged" flag still says it).
  const money = (v) => (v === null || v === undefined || v === '' ? ''
    : cartMoney(v) === DASH ? String(v) : cartMoney(v))
  const priceNow = money(m.old_unit_cost)
  const priceAfter = money(m.cost_changes ? m.new_unit_cost : m.old_unit_cost)
  const priceRows = !m.cost_changes && priceNow === '' ? []
    : [{ label: 'My price', now: priceNow, after: priceAfter, changed: !!m.cost_changes }]
  const table = (rows) => <CompareTable product={product} rows={rows} applied={applied} />
  const kept = Array.isArray(m.flags) && m.flags.includes('kept_text')
  // UI-12 / UI-27: kept_text = his text stays and ours is added below it: two plain blocks, never a diff.
  if (m.description_changes && kept) {
    const added = addedBelow(str(m.old_description), str(m.new_description))
    return (
      <>
        {table(priceRows)}
        {added !== null ? (
          <div className="fill-text fill-blocks">
            <div><span className="fill-text-cap">Your text (kept)</span><Desc text={m.old_description} /></div>
            <div><span className="fill-text-cap">Added below</span><Desc text={added} /></div>
          </div>
        ) : (
          <div className="fill-text">
            <span className="fill-text-cap">{applied ? 'Line text' : 'Line text after Apply'}</span>
            <Desc text={m.new_description} />
          </div>
        )}
      </>
    )
  }
  if (!m.description_changes) {
    return (
      <>
        {table(priceRows)}
        <p className="fill-text fill-nochange">Text: no change</p>
      </>
    )
  }
  const rows = compareRows(str(m.old_description), str(m.new_description))
  if (rows) return table([...priceRows, ...rows])
  return (
    <>
      {table(priceRows)}
      <div className="fill-text fill-blocks">
        <div><span className="fill-text-cap">{nowCap}</span><Desc text={m.old_description} /></div>
        <div><span className="fill-text-cap">{afterCap}</span><Desc text={m.new_description} /></div>
      </div>
    </>
  )
}

// warning = amber (check first, never blocks); blocked = red (Apply is refused).
export function FillCard({ d, busy, note, choices, setChoice, onCheck, onChoose, onApply, onUndo, onRefresh,
  needsCustomer = false, intro = null, warning = null, blocked = null, applyNote = null, title = 'Fill estimate' }) {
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
  // UI-25 / F-230 / UI-32: Before / After only when this plan was really written (carts.fillPlanWritten).
  const sent = fillPlanWritten(f)
  // UI-15: "Preview ready" is cut from the message (the pill says it); problems / errors as sent.
  const text = str(f.problem) || str(f.error) || fillMessageText(str(f.message))
  const refOf = (m) => (isObj(m.product) ? str(m.product.ref) : '')
  // E6b: a matched row the user moved or skipped is a pick; its planned change no longer counts.
  const changes = matched.filter((m) => m.changes && !(choices && choices[refOf(m)]))
  const picked = Object.values(choices || {}).filter((v) => v && v !== 'skip').length
  const working = f.busy || busy
  const modeNote = fillModeNote(f.mode)
  const notice = fillNoticeText(f.notice)
  // UI-1/UI-3 (2026-12-29): the estimate is the card's subtitle (readable folded too); one-line intro;
  // the mode in plain words only when it isn't live (date + raw mode moved to troubleshooting); planned
  // changes as phone rows; Apply full width right under them. Safety texts are shortened, never removed:
  // Needs attention / restore messages, kept text, the job-name warning, apply_blocked, Fix it by hand.
  return (
    <Section className="fill-card" title={title} summary={estimateLine(f.estimate)}
      badge={(
        <span className={`pill fp-list fp-list-${cssToken(f.state) || 'not_filled'}`}>
          {fillStateLabel(f.state)}
        </span>
      )}
      actions={(
        <>
          {f.can_check && (
            <Btn icon={RotateCw} className="btn btn-tertiary" disabled={working} onClick={onCheck}>Check again</Btn>
          )}
          <Btn icon={RefreshCw} className="btn btn-tertiary" onClick={onRefresh}>Refresh</Btn>
        </>
      )}>
      {needsCustomer ? (
        <p className="admin-note">Link a customer first. Then the app finds the customer&rsquo;s estimate.</p>
      ) : (
        intro && !plan && <p className="admin-note">{intro}</p>
      )}
      {modeNote && <p className="admin-note fill-quiet">{modeNote}</p>}
      {notice && <div className="admin-warn fill-notice">{notice}</div>}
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
        <ItemRows label="Planned changes" className="fill-rows">
          {matched.map((m) => {
            const ref = refOf(m)
            const { suggested, others } = lineOptions(plan, { candidates: [m] })
            const pick = (choices && choices[ref]) || ''
            const movable = f.can_apply && ref && canMove
            const flags = flagTexts(m.flags)
            return (
              <ItemRow key={m.key} title={productLabel(m.product)}
                meta={[<TypeGuess key="t" p={m.product} />, movable ? null : `Line: ${lineLabel(m)}`,
                  !m.changes && !flags.length ? 'No change' : null]}
                flags={flags}>
                {movable && (
                  <div className="fill-line-pick">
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
                      <p className="admin-note">{pick === 'skip' ? 'Will be left out.'
                        : 'Moved: fills the picked line on Apply; its old line stays as it is.'}</p>
                    )}
                  </div>
                )}
                {/* UI-24: a moved / skipped row has no preview of its own: the note above says what happens. */}
                {!pick && <PlannedChange m={m} applied={sent} />}
              </ItemRow>
            )
          })}
        </ItemRows>
      )}

      {ambiguous.length > 0 && (
        <div className="fill-ambiguous">
          <p className="admin-note"><strong>Which line?</strong> Pick a line or leave it on Skip.</p>
          <ItemRows label="Which line?" className="fill-rows">
            {ambiguous.map((a) => {
              const ref = isObj(a.product) ? str(a.product.ref) : ''
              const { suggested, others } = lineOptions(plan, a)
              return (
                <ItemRow key={ref} title={productLabel(a.product)}
                  meta={[<TypeGuess key="t" p={a.product} />, str(a.reason)]}>
                  <div className="fill-line-pick fill-choice">
                    <select id={`fill-${ref}`} aria-label={`Line for ${productLabel(a.product)}`}
                      value={(choices && choices[ref]) || ''} disabled={working || !f.can_apply}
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
                  </div>
                </ItemRow>
              )
            })}
          </ItemRows>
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
            <ItemRows label="Lines before the app changed them" className="fill-rows">
              {applied.saved_lines.filter(isObj).map((sl, i) => (
                <ItemRow key={i} title={lineLabel(sl)} amount={<MyPrice>{costChangeText(sl.unit_cost, sl.unit_cost, false)}</MyPrice>}>
                  <div className="fill-text"><Desc text={sl.description} /></div>
                </ItemRow>
              ))}
            </ItemRows>
          ) : (
            <p className="admin-note">The full saved copy is in Details for troubleshooting (saved copy id).</p>
          )}
        </div>
      )}

      {blocked && (
        <div className="admin-alert" role="alert">{blocked}</div>
      )}
      {warning && (
        <div className="admin-warn">{warning}</div>
      )}
      {(f.can_apply || f.can_undo) && (
        <div className="fill-apply">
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
    </Section>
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
        <Field label="Estimate" value={estimateLabel(f.estimate)} />
        <Field label="State" value={str(f.raw_state) || DASH} />
        <Field label="Mode" value={str(f.mode) || DASH} />
        <Field label="Last check" value={fmtDateTime(f.updated_at) || DASH} />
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
