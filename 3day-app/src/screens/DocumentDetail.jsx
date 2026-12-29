import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ADMIN_ONLY_NOTE, applyDocumentFill, chooseDocumentEstimate, deleteDocument, fetchDocument,
  requestDocumentFillCheck, undoDocumentFill,
} from '../lib/api.js'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, DOC_STATUS_LABEL, NO_COST, canDeleteDocument, checkGroups, deleteDocumentPrompt, docTitle, docTypeLabel,
  isReading, money, onyxOrderView, qty, totalsRows, unitPriceText,
} from '../lib/documents.js'
import { calendarDate } from '../lib/format.js'
import { FillCard, FillDetails, useEstimateFill } from './FillEstimate.jsx'
import { ChevronRight, RotateCw, Trash2 } from 'lucide-react'
import { BackButton, Btn, Icon, InfoRows, ItemRow, ItemRows, Section } from './ui.jsx'

const REFRESH_MS = 5000
// An earlier (O2) fill made from this document; new fills are made on the customer page (O3).
// UI-3: one line (the Apply / Undo confirms say what changes).
const ONYX_FILL_INTRO = 'New fills are made on the customer page.'
const CHECK_LABEL = { warn: 'Warning', info: 'Note' }

// UI-6 (chunk 2): the header card = what the document IS, as Settings rows (Vendor · Type · Number ·
// Date · Job name; empty rows left out) + a warnings pill. File / Uploaded / Customer moved to
// "Details for troubleshooting" (the customer is the page you came from).
function Header({ d, warnCount }) {
  const r = isObj(d.result) ? d.result : null
  const done = d.status === 'done'
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">
        Document
        {!done && (
          <span className={`pill job-status status-${String(d.status || '').replace(/[^a-z]/g, '')}`}>
            {DOC_STATUS_LABEL[d.status] || str(d.status) || '?'}
          </span>
        )}
        {warnCount > 0 && <span className="pill doc-warn-badge">{warnCount} warning{warnCount === 1 ? '' : 's'}</span>}
      </h3>
      {r && (
        <InfoRows rows={[
          { label: 'Vendor', value: str(r.vendor) },
          { label: 'Type', value: docTypeLabel(r.document_type) },
          { label: 'Number', value: str(r.document_number) },
          { label: 'Date', value: calendarDate(str(r.document_date)) },
          { label: 'Job name', value: str(r.job_name) },
        ]} />
      )}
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

// UI-7: warnings (then notes) one by one; passed checks folded into ONE "N checks passed" line.
function Checks({ checks }) {
  const { shown, passed } = checkGroups(checks)
  if (!shown.length && !passed.length) return null
  return (
    <div className="admin-card">
      <h3 className="admin-card-title">Checks</h3>
      {shown.length > 0 && (
        <ul className="doc-checks">
          {shown.map((c, i) => (
            <li key={i} className={`doc-check doc-check-${c.level}`}>
              <strong>{CHECK_LABEL[c.level]}:</strong> {c.text}
            </li>
          ))}
        </ul>
      )}
      {passed.length > 0 && (
        <details className="admin-fold doc-checks-passed">
          <summary>{passed.length} {passed.length === 1 ? 'check' : 'checks'} passed</summary>
          <ul className="doc-checks">
            {passed.map((t, i) => <li key={i} className="doc-check doc-check-ok">{t}</li>)}
          </ul>
        </details>
      )}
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

// UI-6: printed totals as the last rows of a list, like a receipt (only values on the PDF, Total bold).
function Receipt({ rows, note = 'Totals as printed' }) {
  if (!rows.length) return null
  return (
    <div className="doc-receipt">
      <h4 className="doc-section-title">{note}</h4>
      <InfoRows rows={rows} />
    </div>
  )
}

// `fold`: the main lines list is a Section (C1b); the copy inside troubleshooting stays a plain card.
// UI-1 (2026-12-29): one phone row per line: name + line total, then "Part # · Qty 2 ea · $199.00
// each · details · notes" (empty values left out). UI-6: the printed totals close the list.
function Lines({ lines, totals = null, fold = false }) {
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
      {totals && <Receipt rows={totalsRows(totals)} />}
    </Wrap>
  )
}

// Stage O1: an Onyx order preview. Each kit is ONE row (its parts are included in the kit,
// never priced); add-ons below; the order's total cost closes the list. Only labeled cost counts
// as a price (server: onyx_order). UI-7: job name / reference only when the header doesn't show
// the same value already.
function OnyxOrder({ v, header }) {
  const note = v.priceNote
  const h = isObj(header) ? header : {}
  const differs = (val, shown) => (val !== DASH && val !== str(shown) ? val : null)
  return (
    <Section title="Onyx order">
      <InfoRows rows={[
        { label: 'Job name', value: differs(v.jobName, h.job_name) },
        { label: 'Reference', value: differs(v.reference, h.document_number) },
        { label: 'P.O.', value: v.po },
      ]} />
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
      <Receipt note="Order total" rows={[{ label: 'Total cost', value: v.totalCost, strong: true }]} />
    </Section>
  )
}

// UI-6: everything about the FILE (and the raw reads) in one fold; nothing removed, only moved here.
function Troubleshooting({ d, r, onyx }) {
  return (
    <details className="admin-trouble">
      <summary>Details for troubleshooting</summary>
      <div className="admin-card">
        <h3 className="admin-card-title">File</h3>
        <InfoRows rows={[
          { label: 'File', value: str(d.filename) },
          { label: 'Uploaded', value: fmtDateTime(d.created_at) },
          { label: 'Customer', value: str(d.customer_name) },
          { label: 'Status', value: str(d.status) },
          { label: 'Document id', value: str(d.id) },
        ]} />
      </div>
      {isObj(d.fill) && <div className="admin-card"><FillDetails fill={d.fill} /></div>}
      {r && onyx && (onyx.linesAsRead.length > 0 ? (
        <>
          <p className="admin-note">
            Lines as read, NOT checked: their prices and kit parts aren&rsquo;t used in the
            material list.
          </p>
          <Lines lines={onyx.linesAsRead} totals={r.totals} />
        </>
      ) : <Lines lines={r.lines} totals={r.totals} />)}
    </details>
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
  const warnCount = r ? checkGroups(r.checks).shown.filter((c) => c.level === 'warn').length : 0
  // UI-7 (chunk 2): one column: header -> the estimate (pointer / earlier O2 fill) -> the content
  // (Onyx order, or the lines with the printed totals) -> checks -> troubleshooting -> Delete.
  return (
    <div className="doc-cust-page doc-page">
      <Header d={d} warnCount={warnCount} />
      {/* O3: the estimate is filled from the customer page; an earlier O2 record of this
          document stays here (history + Undo only). */}
      {/* UI-20: the pointer is one plain link row (no fold, no sentence); an earlier O2 record is
          titled "Earlier fill" so the page never shows two "Fill estimate" cards. */}
      {d.fill_customer_page != null && (
        <div className="admin-card">
          <a className="doc-fill-link" href={`#documents/c/${encodeURIComponent(String(d.fill_customer_page))}`}>
            <span>Fill estimate on the customer page</span><Icon icon={ChevronRight} />
          </a>
        </div>
      )}
      {isObj(d.fill) && fill && (
        <FillCard d={d} title="Earlier fill" busy={fill.busy} note={fill.note} choices={fill.choices} setChoice={fill.setChoice}
          onCheck={fill.onCheck} onChoose={fill.onChoose} onApply={fill.onApply} onUndo={fill.onUndo}
          onRefresh={fill.onRefresh} intro={ONYX_FILL_INTRO}
          applyNote={notAdmin ? ADMIN_ONLY_NOTE : null} />
      )}
      {onyx && <OnyxOrder v={onyx} header={r} />}
      {r && !onyx && <Lines lines={r.lines} totals={r.totals} fold />}
      {r && <Checks checks={r.checks} />}
      <Troubleshooting d={d} r={r} onyx={onyx} />
      <div className="admin-card admin-delete">
        <h3 className="admin-card-title">Delete document</h3>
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
        {deleteNote && <p className="admin-note is-error" role="alert">{deleteNote}</p>}
      </div>
    </div>
  )
}

// One vendor document: header, the estimate pointer, Onyx order / lines + totals, checks,
// troubleshooting, Delete.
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
            {(r && str(r.vendor) && docTitle(r)) || (d && str(d.filename)) || 'Vendor document'}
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
