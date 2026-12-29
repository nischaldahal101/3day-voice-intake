import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ADMIN_ONLY_NOTE, applyDocumentFill, chooseDocumentEstimate, deleteDocument, fetchDocument,
  requestDocumentFillCheck, undoDocumentFill,
} from '../lib/api.js'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, DOC_STATUS_LABEL, NO_COST, canDeleteDocument, deleteDocumentPrompt, docTypeLabel, isReading, money,
  onyxOrderView, qty, textOr, unitPriceText,
} from '../lib/documents.js'
import { FillCard, FillDetails, useEstimateFill } from './FillEstimate.jsx'
import { ChevronRight, RotateCw, Trash2 } from 'lucide-react'
import { BackButton, Btn, Icon, ItemRow, ItemRows, Section } from './ui.jsx'

const REFRESH_MS = 5000
// An earlier (O2) fill made from this document; new fills are made on the customer page (O3).
// UI-3: one line (the Apply / Undo confirms say what changes).
const ONYX_FILL_INTRO = 'Earlier fill from this document. New fills are made on the customer page.'
const CHECK_LABEL = { warn: 'Warning', ok: 'OK', info: 'Note' }

function Field({ label, value }) {
  return (
    <div className="admin-field">
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  )
}

function Header({ d }) {
  const r = isObj(d.result) ? d.result : {}
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">
        Document
        <span className={`pill job-status status-${String(d.status || '').replace(/[^a-z]/g, '')}`}>
          {DOC_STATUS_LABEL[d.status] || str(d.status) || '?'}
        </span>
      </h3>
      <dl className="admin-fields">
        <Field label="Vendor" value={textOr(r.vendor)} />
        <Field label="Type" value={d.result ? docTypeLabel(r.document_type) : DASH} />
        <Field label="Number" value={textOr(r.document_number)} />
        <Field label="Date" value={textOr(r.document_date)} />
        <Field label="Job name" value={textOr(r.job_name)} />
        <Field label="Customer" value={textOr(d.customer_name)} />
        <Field label="File" value={textOr(d.filename)} />
        <Field label="Uploaded" value={fmtDateTime(d.created_at) || DASH} />
      </dl>
      {d.status === 'failed' && (
        <div className="admin-alert" role="alert">
          <strong>Couldn&rsquo;t read this document.</strong> {str(d.error) || 'Unknown error.'}
        </div>
      )}
      {isReading(d) && <p className="admin-note">Reading the document… this page refreshes itself.</p>}
      {d.stuck && (
        <p className="admin-note is-error">
          This document has been waiting for a long time; the reader probably stopped. Delete it
          and upload it again.
        </p>
      )}
    </div>
  )
}

function Checks({ checks }) {
  const list = Array.isArray(checks) ? checks.filter(isObj) : []
  if (!list.length) return null
  const order = { warn: 0, info: 1, ok: 2 }
  const sorted = [...list].sort((a, b) => (order[a.level] ?? 3) - (order[b.level] ?? 3))
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">Checks</h3>
      <ul className="doc-checks">
        {sorted.map((c, i) => (
          <li key={i} className={`doc-check doc-check-${c.level === 'warn' ? 'warn' : c.level === 'ok' ? 'ok' : 'info'}`}>
            <strong>{CHECK_LABEL[c.level] || 'Note'}:</strong> {str(c.message) || str(c.code) || DASH}
          </li>
        ))}
      </ul>
    </div>
  )
}

// The pre-C1b card: a title and its content, no fold.
function PlainCard({ title, children }) {
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">{title}</h3>
      {children}
    </div>
  )
}

// `fold`: the main lines list is a Section (C1b); the copy inside troubleshooting stays a plain card.
// UI-1 (2026-12-29): one phone row per line: name + line total, then "Part # · Qty 2 ea · $199.00
// each · details · notes" (empty values left out).
function Lines({ lines, fold = false }) {
  const list = Array.isArray(lines) ? lines.filter(isObj) : []
  const Wrap = fold ? Section : PlainCard
  return (
    <Wrap title={`Lines (${list.length})`}>
      {!list.length ? (
        <p className="admin-note">No product lines.</p>
      ) : (
        <ItemRows label="Lines">
          {list.map((l, i) => {
            const name = str(l.name)
            const total = typeof l.line_total === 'number' && Number.isFinite(l.line_total)
            const q = typeof l.quantity === 'number' && Number.isFinite(l.quantity)
              ? `Qty ${qty(l.quantity)}${str(l.unit) ? ` ${str(l.unit)}` : ''}` : null
            return (
              <ItemRow key={i} title={name || str(l.part_number) || 'Line'}
                amount={total ? money(l.line_total) : unitPriceText(l.unit_price, l.quantity)}
                meta={[name ? str(l.part_number) : null, q,
                  // F-219: the unit price whenever it says something the total doesn't (qty 1 with a
                  // different total, or no quantity); hidden only when it equals the line total.
                  total && typeof l.unit_price === 'number' && Number.isFinite(l.unit_price) && l.unit_price !== l.line_total
                    ? `${money(l.unit_price)} each` : null, str(l.details), str(l.notes)]} />
            )
          })}
        </ItemRows>
      )}
    </Wrap>
  )
}

function Totals({ totals }) {
  const t = isObj(totals) ? totals : {}
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">Totals (as printed)</h3>
      <dl className="admin-fields">
        <Field label="Subtotal" value={money(t.subtotal)} />
        <Field label="Tax" value={money(t.tax)} />
        <Field label="Freight" value={money(t.freight)} />
        <Field label="Total" value={money(t.total)} />
      </dl>
    </div>
  )
}

// Stage O1: an Onyx order preview. Each kit is ONE row (its parts are included in the kit,
// never priced); add-ons below. Only labeled cost counts as a price (server: onyx_order).
function OnyxOrder({ v }) {
  const note = v.priceNote
  return (
    <Section title="Onyx order">
      <dl className="admin-fields">
        <Field label="Job name" value={v.jobName} />
        <Field label="Reference" value={v.reference} />
        <Field label="P.O." value={v.po} />
        <Field label="Total cost" value={v.totalCost} />
      </dl>
      <ul className="doc-checks">
        <li className={`doc-check doc-check-${note.level}`}>{note.text}</li>
      </ul>
      {/* UI-1: kits then add-ons as phone rows; a kit's parts stay folded inside its row. */}
      {(v.kits.length > 0 || v.items.length > 0) && (
        <ItemRows label="Kits and add-ons">
          {v.kits.map((k, i) => (
            <ItemRow key={`k${i}`} title={k.title} amount={k.cost !== NO_COST ? k.cost : null}
              meta={['1 kit', k.summary, k.type]} flags={[k.cost === NO_COST ? NO_COST : null]}>
              {k.parts.length > 0 && (
                <details className="admin-fold">
                  <summary>{k.parts.length} {k.parts.length === 1 ? 'part' : 'parts'} included in the kit</summary>
                  <ul className="admin-note">
                    {k.parts.map((p, j) => <li key={j}>{p}</li>)}
                  </ul>
                </details>
              )}
            </ItemRow>
          ))}
          {v.items.map((it, i) => (
            <ItemRow key={`i${i}`} title={it.title} amount={it.cost !== NO_COST ? it.cost : null}
              meta={[it.itemNo, it.colorFinish, it.qty !== DASH ? `Qty ${it.qty}` : null, it.type]}
              flags={[it.cost === NO_COST ? NO_COST : null,
                it.perPieceUnclear ? `Cost for all ${it.qty}? Check per piece` : null]} />
          ))}
        </ItemRows>
      )}
      {!v.kits.length && !v.items.length && (
        <p className="admin-note">No kits or add-ons were read from this order.</p>
      )}
    </Section>
  )
}

// Body (exported so it can be rendered with fixture data).
export function DocumentDetailBody({ d, onDelete, deleting, deleteNote, isAdmin = null, fill = null }) {
  const r = isObj(d.result) ? d.result : null
  const onyx = r ? onyxOrderView(r) : null
  // O2: a running fill or an unconfirmed write blocks Delete (the server refuses it too).
  const fillBlocked = isObj(d.fill) ? str(d.fill.delete_blocked) || '' : ''
  const canDelete = canDeleteDocument(d) && !fillBlocked
  const notAdmin = isAdmin === false
  return (
    <div className="admin-detail">
      <div className="admin-col">
        <Header d={d} />
      </div>
      <div className="admin-col">
        {r && <Checks checks={r.checks} />}
        {r && <Totals totals={r.totals} />}
      </div>
      <div className="admin-col admin-col-full">
        {/* O3: the estimate is filled from the customer page; an earlier O2 record of this
            document stays here (history + Undo only). */}
        {d.fill_customer_page != null && (
          <Section title="Fill estimate">
            <p className="admin-note">
              {str(d.fill_note) || 'Fill the estimate from the customer page.'}{' '}
              <a className="link-nav" href={`#documents/c/${encodeURIComponent(String(d.fill_customer_page))}`}>
                Open the customer page<Icon icon={ChevronRight} />
              </a>
            </p>
          </Section>
        )}
        {isObj(d.fill) && fill && (
          <FillCard d={d} busy={fill.busy} note={fill.note} choices={fill.choices} setChoice={fill.setChoice}
            onCheck={fill.onCheck} onChoose={fill.onChoose} onApply={fill.onApply} onUndo={fill.onUndo}
            onRefresh={fill.onRefresh} intro={ONYX_FILL_INTRO}
            applyNote={notAdmin ? ADMIN_ONLY_NOTE : null} />
        )}
        {onyx && <OnyxOrder v={onyx} />}
        {r && !onyx && <Lines lines={r.lines} fold />}
        {r && onyx && (
          <details className="admin-trouble">
            <summary>Details for troubleshooting</summary>
            {isObj(d.fill) && <div className="admin-card"><FillDetails fill={d.fill} /></div>}
            {onyx.linesAsRead.length > 0 ? (
              <>
                <p className="admin-note">
                  Lines as read, NOT checked: their prices and kit parts aren&rsquo;t used in the
                  material list.
                </p>
                <Lines lines={onyx.linesAsRead} />
              </>
            ) : <Lines lines={r.lines} />}
          </details>
        )}
        <div className="admin-card admin-delete">
          <h3 className="admin-card-title">Delete</h3>
          <p className="admin-note">
            Removes this document (the PDF and what was read from it) from this app.
          </p>
          <Btn icon={Trash2} className="btn btn-danger" disabled={!canDelete || deleting || notAdmin}
            onClick={onDelete}>
            {deleting ? 'Deleting…' : 'Delete document'}
          </Btn>
          {notAdmin && <p className="admin-note">{ADMIN_ONLY_NOTE}</p>}
          {!notAdmin && !canDelete && (
            <p className="admin-note">{fillBlocked || 'It is still being read. Wait until it is done or failed.'}</p>
          )}
          {deleteNote && <p className="admin-note is-error">{deleteNote}</p>}
        </div>
      </div>
    </div>
  )
}

// One vendor document: header, checks (warnings first), lines, totals, Delete.
export default function DocumentDetail({ docId, onBack, onDeleted, isAdmin = null }) {
  const [d, setD] = useState(null)
  const [error, setError] = useState(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteNote, setDeleteNote] = useState(null)
  const [tick, setTick] = useState(0)
  const mounted = useRef(true)
  const reqSeq = useRef(0)        // F-112 (as carts): a response older than one shown is dropped
  const appliedSeq = useRef(0)

  const load = useCallback(async () => {
    const seq = ++reqSeq.current
    const data = await fetchDocument(docId)
    if (mounted.current && seq > appliedSeq.current) {
      appliedSeq.current = seq
      setD(data)
    }
    return data
  }, [docId])

  // O2: Onyx order -> fill the customer's estimate (same card + bounded wait as carts).
  const fill = useEstimateFill(d, setD, load, {
    check: () => requestDocumentFillCheck(docId),
    choose: (estimateId) => chooseDocumentEstimate(docId, estimateId),
    apply: (picked, shown) => applyDocumentFill(docId, picked, shown),
    undo: (shown) => undoDocumentFill(docId, shown),
  })

  useEffect(() => {
    mounted.current = true
    setD(null)
    setError(null)
    load().catch((e) => { if (mounted.current) setError((e && e.message) || String(e)) })
    return () => { mounted.current = false }
  }, [load])

  // Still being read: refresh every 5 s (a transient failure just tries again).
  const reading = isReading(d)
  useEffect(() => {
    if (!reading || deleting) return undefined
    const t = setTimeout(() => {
      load().catch((e) => {
        if (!mounted.current) return
        if (e && e.status === 404) setError((e && e.message) || String(e))
        else setTick((n) => n + 1)
      })
    }, REFRESH_MS)
    return () => clearTimeout(t)
  }, [reading, d, deleting, load, tick])

  const onDelete = async () => {
    if (!d || isAdmin === false) return
    const ok = window.confirm(deleteDocumentPrompt(str(d.filename), str(d.customer_name)))
    if (!ok) return
    setDeleting(true)
    setDeleteNote(null)
    try {
      await deleteDocument(docId)
      if (mounted.current) onDeleted(docId)
    } catch (e) {
      if (!mounted.current) return
      setDeleting(false)
      setDeleteNote((e && e.message) || String(e))
      load().catch(() => { /* keep the current view */ })
    }
  }

  const r = d && isObj(d.result) ? d.result : null
  return (
    <section className="screen screen-admin screen-documents">
      <header className="topbar">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <span className="topbar-eyebrow">Vendor document</span>
          <h2 className="topbar-title">
            {(r && str(r.vendor)) || (d && str(d.filename)) || 'Vendor document'}
          </h2>
        </div>
      </header>
      <div className="admin-body">
        {error && (
          <div className="state error">
            <p><strong>Couldn&rsquo;t load this document.</strong></p>
            <p className="state-detail">{error}</p>
            <Btn icon={RotateCw} className="btn btn-secondary" onClick={() => {
              setError(null)
              load().catch((e) => setError((e && e.message) || String(e)))
            }}>Retry</Btn>
          </div>
        )}
        {!error && !d && <div className="state loading">Loading…</div>}
        {!error && d && (
          <DocumentDetailBody d={d} onDelete={onDelete} deleting={deleting} deleteNote={deleteNote}
            isAdmin={isAdmin} fill={fill} />
        )}
      </div>
    </section>
  )
}
