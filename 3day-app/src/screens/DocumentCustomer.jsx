import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ADMIN_ONLY_NOTE, applyCustomerFill, chooseCustomerEstimate, deleteDocument, fetchDocumentCustomer,
  requestCustomerFillCheck, requestVendorListSend, setMaterialItemRemoved, undoCustomerFill,
} from '../lib/api.js'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, DOC_STATUS_LABEL, canDeleteDocument, count, customerPageNeedsRefresh, deleteDocumentPrompt,
  docTypeLabel, listStatusLabel, money, qty, textOr,
} from '../lib/documents.js'
import { FillCard, FillDetails, useEstimateFill } from './FillEstimate.jsx'
import { EMAIL_RE, telHref } from './CustomerProfileCard.jsx'
import { formatCustomerDate } from '../lib/format.js'
import { ArrowLeft, RefreshCw, RotateCw, Send, Trash2, Undo2, Upload } from 'lucide-react'
import { BackButton, Btn, IconButton } from './ui.jsx'

const REFRESH_MS = 5000
const SEND_POLL_MS = 3000
const SEND_POLL_MAX = 40 // ~2 min waiting for the worker to record the send / list rebuild
const ONYX_FILL_INTRO = "Fills your estimate's shower and accessories lines from the Onyx orders " +
  'above. Nothing changes until you press Apply.'

// O3: every document whose job name doesn't match the customer, as one warning (or null).
function jobNameWarning(list) {
  const w = Array.isArray(list) ? list.filter(isObj) : []
  if (!w.length) return null
  const names = w.map((x) => str(x.filename) || str(x.document_id)).filter(Boolean).join(', ')
  return `The job name on ${w.length === 1 ? 'this document' : 'these documents'} doesn't match ` +
    `the customer: ${names}. Check they belong to this customer.`
}

function cssToken(s) {
  return String(s || '').replace(/[^a-z_]/g, '')
}

// O3 UI: name + phone / email / address on one compact row (ids live in troubleshooting).
function CustomerHeader({ customer, fallback }) {
  const c = isObj(customer) ? customer : {}
  const name = str(c.display_name) || `${str(c.first_name) || ''} ${str(c.last_name) || ''}`.trim() || fallback
  // Same link rules as CustomerProfileCard (F-156): extensions never dialled, no digits = plain text.
  const phone = str(c.phone) && str(c.phone).trim()
  const email = str(c.email) && str(c.email).trim()
  const tel = phone && telHref(phone)
  const company = str(c.company_name) && str(c.company_name).trim()
  const bits = [
    phone && (tel ? <a key="p" href={tel}>{phone}</a> : <span key="p">{phone}</span>),
    email && (EMAIL_RE.test(email) ? <a key="e" href={`mailto:${email}`}>{email}</a> : <span key="e">{email}</span>),
    str(c.address) && <span key="a">{str(c.address)}</span>,
  ].filter(Boolean)
  return (
    <div className="admin-card">
      <h2 className="cust-head-name">{name}</h2>
      {company && company !== name && <p className="cust-head-company">{company}</p>}
      {bits.length > 0 && <div className="cust-head-row">{bits}</div>}
    </div>
  )
}

function Documents({ docs, onOpen, onDelete, deletingId, rowErrors, isAdmin, onUpload, canUpload }) {
  const list = Array.isArray(docs) ? docs.filter((d) => isObj(d) && typeof d.id === 'string') : []
  const errs = isObj(rowErrors) ? rowErrors : {}
  return (
    <div className="admin-card">
      <div className="card-head">
        <h3 className="admin-card-title">Documents ({list.length})</h3>
        <div className="card-actions">
          <Btn icon={Upload} className="btn btn-secondary" onClick={onUpload} disabled={!canUpload}>Upload document</Btn>
        </div>
      </div>
      {isAdmin === false && list.length > 0 && <p className="admin-note">Delete: {ADMIN_ONLY_NOTE}</p>}
      {!list.length ? <p className="admin-note">No documents.</p> : (
        <div className="admin-table doc-cust-docs" role="table" aria-label="Documents">
          <div className="admin-tr admin-th" role="row">
            <span role="columnheader">Date</span>
            <span role="columnheader">Vendor</span>
            <span role="columnheader">Type</span>
            <span role="columnheader">File</span>
            <span role="columnheader">Status</span>
            <span role="columnheader">Lines</span>
            <span role="columnheader"><span className="visually-hidden">Delete</span></span>
          </div>
          {list.map((d) => {
            const warns = count(d.warn_count) || 0
            const lines = count(d.line_count)
            const notAdmin = isAdmin === false
            const canDelete = canDeleteDocument(d) && !notAdmin
            const isDeleting = deletingId === d.id
            // A focusable row (not a <button>: the Delete button sits inside it).
            const open = () => onOpen(d.id)
            const onKey = (e) => {
              if (e.target !== e.currentTarget) return // keys on the Delete button stay there
              if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open() }
            }
            return (
              <div key={d.id} role="row" tabIndex={0} onClick={open} onKeyDown={onKey}
                aria-label={`Open ${str(d.filename) || 'document'}`}
                className={`admin-tr admin-row${d.status === 'failed' ? ' is-attention' : ''}`}>
                <span className="admin-td admin-td-date" role="cell">{fmtDateTime(d.created_at) || DASH}</span>
                <span className="admin-td" role="cell"><span className="admin-cell-label">Vendor </span>{str(d.vendor) || DASH}</span>
                <span className="admin-td" role="cell"><span className="admin-cell-label">Type </span>{d.status === 'done' ? docTypeLabel(d.document_type) : DASH}</span>
                <span className="admin-td doc-td-file" role="cell"><span className="admin-cell-label">File </span>{str(d.filename) || DASH}</span>
                <span className="admin-td" role="cell">
                  <span className={`pill job-status status-${cssToken(d.status)}`}>
                    {DOC_STATUS_LABEL[d.status] || str(d.status) || '?'}
                  </span>
                  {d.stuck && <span className="admin-sub"> · stuck</span>}
                </span>
                <span className="admin-td" role="cell">
                  <span className="admin-cell-label">Lines </span>{lines !== null ? lines : DASH}
                  {warns > 0 && <span className="pill doc-warn-badge">{warns} warning{warns === 1 ? '' : 's'}</span>}
                </span>
                <span className="admin-td doc-td-delete" role="cell">
                  <Btn icon={Trash2} type="button" className="btn btn-danger btn-row-delete"
                    disabled={!canDelete || !!deletingId}
                    aria-describedby={!notAdmin && !canDelete ? `why-${d.id}` : undefined}
                    aria-label={`Delete ${str(d.filename) || 'document'}`}
                    onClick={(e) => { e.stopPropagation(); onDelete(d) }}
                    onKeyDown={(e) => e.stopPropagation()}>
                    {isDeleting ? 'Deleting…' : 'Delete'}
                  </Btn>
                </span>
                {!notAdmin && !canDelete && (
                  <span id={`why-${d.id}`} className="doc-delete-why">Still being read. Delete works once it is done or failed.</span>
                )}
                {errs[d.id] && (
                  <span className="admin-note is-error doc-row-error" role="alert"
                    onClick={(e) => e.stopPropagation()}>
                    {errs[d.id]}
                  </span>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

// O3 UI: the "Vendor materials" list and its FieldPulse status in ONE card (it is what Send sends).
function MaterialList({ preview, fp, onSend, onRefresh, sending, sendNote, isAdmin, onRemove, onRestore,
  itemBusy, itemNote }) {
  const p = isObj(preview) ? preview : {}
  const f = isObj(fp) ? fp : {}
  const notAdmin = isAdmin === false
  const attention = f.status === 'attention'
  const sections = Array.isArray(p.sections) ? p.sections.filter(isObj) : []
  const removed = Array.isArray(p.removed) ? p.removed.filter((r) => isObj(r) && str(r.key)) : []
  return (
    <div className="admin-card">
      <div className="card-head">
        <h3 className="admin-card-title">
          Material list
          <span className={`pill fp-list fp-list-${cssToken(f.status) || 'not_sent'}`}>
            {listStatusLabel(f.status)}
          </span>
        </h3>
        <div className="card-actions">
          <Btn icon={Send} className="btn btn-primary" onClick={onSend} disabled={sending || notAdmin}>
            {sending ? 'Sending…' : attention ? 'Retry' : 'Send to FieldPulse'}
          </Btn>
          <Btn icon={RefreshCw} className="btn btn-tertiary" onClick={onRefresh}>Refresh</Btn>
        </div>
      </div>
      <p className="admin-note">
        Sent to FieldPulse as &ldquo;{str(p.title) || 'Vendor materials'}&rdquo;. Mike&rsquo;s own lists are never touched.
        {f.updated_at ? ` Last update ${fmtDateTime(f.updated_at)}.` : ''}
      </p>
      {f.last_error && (
        <div className={attention ? 'admin-alert' : 'admin-warn'} role={attention ? 'alert' : undefined}>
          {str(f.last_error)}
        </div>
      )}
      {notAdmin && <p className="admin-note">{ADMIN_ONLY_NOTE}</p>}
      {sendNote && <p className="admin-note">{sendNote}</p>}
      {!sections.length && <p className="admin-note">No lines yet.</p>}
      {sections.map((sec, si) => {
        const lines = Array.isArray(sec.lines) ? sec.lines.filter(isObj) : []
        return (
          <div key={si}>
            <h4 className="doc-section-title">{str(sec.vendor) || 'Other'} ({lines.length})</h4>
            <div className="doc-lines-wrap">
              <table className="doc-lines">
                <thead>
                  <tr>
                    <th>Item</th><th>SKU</th><th className="num">Qty</th>
                    <th className="num">Unit price</th><th>Flags</th><th>Description</th>
                    {onRemove && <th aria-label="Remove" />}
                  </tr>
                </thead>
                <tbody>
                  {lines.map((l, i) => {
                    const flags = Array.isArray(l.flags) ? l.flags.filter((x) => typeof x === 'string') : []
                    return (
                      <tr key={i}>
                        <td data-label="Item">{textOr(l.title)}</td>
                        <td data-label="SKU">{textOr(l.sku)}</td>
                        <td data-label="Qty" className="num">{qty(l.quantity)}</td>
                        <td data-label="Unit price" className="num">{money(l.unit_price)}</td>
                        <td data-label="Flags">
                          {flags.length ? flags.map((x) => <span key={x} className="doc-flag">{x}</span>) : DASH}
                        </td>
                        <td data-label="Description">{textOr(l.description)}</td>
                        {onRemove && (
                          <td data-label="Remove">
                            {Array.isArray(l.keys) && l.keys.length > 0 && (
                              <IconButton icon={Trash2} className="btn btn-tertiary doc-remove" disabled={itemBusy}
                                label={`Remove ${str(l.title) || 'item'} from the estimate and list`}
                                onClick={() => onRemove(l.keys, str(l.title))} />
                            )}
                          </td>
                        )}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )
      })}
      {itemNote && <p className="admin-note">{itemNote}</p>}
      {removed.length > 0 && (
        <details className="admin-fold">
          <summary>Removed ({removed.length})</summary>
          <p className="admin-note">Left out of the estimate fill and the material list. The documents are unchanged.</p>
          <ul className="doc-checks">
            {removed.map((r) => (
              <li key={r.key} className="doc-check doc-check-info">
                {str(r.title) || str(r.sku) || r.key}{str(r.filename) ? ` (${str(r.filename)})` : ''}{' '}
                {onRestore && (
                  <Btn icon={Undo2} className="btn btn-tertiary" disabled={itemBusy} onClick={() => onRestore(r.key)}
                    aria-label={`Put back ${str(r.title) || str(r.sku) || 'item'}`}>
                    Put back
                  </Btn>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

// O3 UI: ONE fold with every id and the raw records (nothing removed, only moved here).
function Troubleshooting({ d }) {
  const f = isObj(d.fieldpulse) ? d.fieldpulse : {}
  const p = isObj(d.preview) ? d.preview : {}
  const c = isObj(d.customer) ? d.customer : {}
  return (
    <details className="admin-trouble">
      <summary>Details for troubleshooting</summary>
      <div className="admin-card">
        <h3 className="admin-card-title">Ids</h3>
        <dl className="admin-fields">
          <div className="admin-field"><dt>FieldPulse customer id</dt><dd>{textOr(str(c.id) || str(d.customer_id))}</dd></div>
          {formatCustomerDate(str(c.created_at)) && (
            <div className="admin-field"><dt>Customer since</dt><dd>{formatCustomerDate(str(c.created_at))}</dd></div>
          )}
          <div className="admin-field"><dt>Material list id</dt><dd>{f.list_id ? String(f.list_id) : DASH}</dd></div>
          <div className="admin-field"><dt>Estimate id</dt><dd>{isObj(d.fill) && isObj(d.fill.estimate) && d.fill.estimate.id ? String(d.fill.estimate.id) : DASH}</dd></div>
        </dl>
      </div>
      <div className="admin-card">
        <h3 className="admin-card-title">Material list: last FieldPulse request</h3>
        <dl className="admin-fields">
          <div className="admin-field"><dt>Status</dt><dd>{textOr(f.raw_status)}</dd></div>
          <div className="admin-field"><dt>Mode</dt><dd>{textOr(f.mode)}</dd></div>
          <div className="admin-field"><dt>Lines / documents</dt>
            <dd>{count(p.line_count) ?? 0} line(s) from {count(p.document_count) ?? 0} read document(s)</dd></div>
        </dl>
        {str(p.notes) && (
          <details className="admin-raw">
            <summary>List notes (sent with the list)</summary>
            <p className="doc-list-notes">{p.notes}</p>
          </details>
        )}
        <details className="admin-raw">
          <summary>Request</summary>
          <pre>{f.last_request ? JSON.stringify(f.last_request, null, 2) : DASH}</pre>
        </details>
        <details className="admin-raw">
          <summary>Response</summary>
          <pre>{f.last_response ? JSON.stringify(f.last_response, null, 2) : DASH}</pre>
        </details>
        <details className="admin-raw">
          <summary>Recent attempts</summary>
          <pre>{Array.isArray(f.history) && f.history.length ? JSON.stringify(f.history, null, 2) : DASH}</pre>
        </details>
      </div>
      {isObj(d.fill) && <div className="admin-card"><FillDetails fill={d.fill} /></div>}
    </details>
  )
}

// Body (exported so it can be rendered with fixture data).
export function DocumentCustomerBody({
  d, onOpenDocument, onUpload, onSend, onRefresh, sending, sendNote, onDeleteDocument, deletingId,
  rowErrors, isAdmin = null, fill = null, onRemove = null, onRestore = null, itemBusy = false,
  itemNote = null,
}) {
  const notAdmin = isAdmin === false
  return (
    <div className="doc-cust-page">
      <CustomerHeader customer={d.customer} fallback={str(d.customer_name) || `Customer #${str(d.customer_id) || ''}`} />
      <Documents docs={d.documents} onOpen={onOpenDocument} onDelete={onDeleteDocument}
        deletingId={deletingId} rowErrors={rowErrors} isAdmin={isAdmin} onUpload={onUpload}
        canUpload={isObj(d.customer)} />
      <MaterialList preview={d.preview} fp={d.fieldpulse} onSend={onSend} onRefresh={onRefresh}
        sending={sending} sendNote={sendNote} isAdmin={isAdmin} onRemove={onRemove} onRestore={onRestore}
        itemBusy={itemBusy} itemNote={itemNote} />
      {isObj(d.fill) && fill && (
        <FillCard d={d} busy={fill.busy} note={fill.note} choices={fill.choices} setChoice={fill.setChoice}
          onCheck={fill.onCheck} onChoose={fill.onChoose} onApply={fill.onApply} onUndo={fill.onUndo}
          onRefresh={fill.onRefresh} intro={ONYX_FILL_INTRO}
          blocked={str(d.fill.apply_blocked) || null}
          warning={jobNameWarning(d.job_name_warnings)}
          applyNote={notAdmin ? ADMIN_ONLY_NOTE : null} />
      )}
      <Troubleshooting d={d} />
    </div>
  )
}

// One customer's vendor documents: who, FieldPulse list status + Send/Retry,
// upload for this customer, documents, the combined list preview.
export default function DocumentCustomer({
  customerId, onBack, onOpenDocument, onUpload, isAdmin = null,
}) {
  const [d, setD] = useState(null)
  const [error, setError] = useState(null)
  const [tick, setTick] = useState(0)
  // null | 'send' (manual send pending) | 'list' (list rebuild after a delete pending)
  const [waiting, setWaiting] = useState(null)
  const sending = waiting === 'send'
  const [sendNote, setSendNote] = useState(null)
  const [deletingId, setDeletingId] = useState(null)
  const [rowErrors, setRowErrors] = useState({})
  const [gone, setGone] = useState(false) // every document deleted, nothing left to show
  const mounted = useRef(true)
  const waitRef = useRef(null) // {since, polls, kind} while waiting for the worker
  const deletedRef = useRef(new Set()) // ids deleted here; an in-flight older load can't bring them back
  const loadSeq = useRef(0) // only the newest load applies (F-86)
  const [itemBusy, setItemBusy] = useState(false)
  const [itemNote, setItemNote] = useState(null)

  // Resolves to the data, or null when a newer load started meanwhile (its answer is
  // stale: dropped whole, success or error, so it can't undo a delete or a newer status).
  const load = useCallback(async () => {
    const seq = ++loadSeq.current
    let data
    try {
      data = await fetchDocumentCustomer(customerId)
    } catch (e) {
      if (seq !== loadSeq.current) return null
      throw e
    }
    if (seq !== loadSeq.current) return null
    if (isObj(data) && Array.isArray(data.documents) && deletedRef.current.size) {
      data.documents = data.documents.filter((x) => !(isObj(x) && deletedRef.current.has(x.id)))
    }
    if (mounted.current) setD(data)
    return data
  }, [customerId])

  // O3: the estimate fill (same card + bounded wait as carts; load drops stale answers -> null).
  const fill = useEstimateFill(d, setD, load, {
    check: () => requestCustomerFillCheck(customerId),
    choose: (estimateId) => chooseCustomerEstimate(customerId, estimateId),
    apply: (picked, shown) => applyCustomerFill(customerId, picked, shown),
    undo: (shown) => undoCustomerFill(customerId, shown),
  })

  // O3: ✕ (every key of a merged row) / Put back. The server queues the list sync + a new preview.
  const changeItems = async (keys, removed) => {
    if (itemBusy) return
    setItemBusy(true)
    setItemNote(null)
    try {
      for (const k of keys) await setMaterialItemRemoved(customerId, k, removed)
      if (mounted.current) setItemNote(removed ? 'Removed. The estimate preview and the material list update shortly.'
        : 'Put back. The estimate preview and the material list update shortly.')
    } catch (e) {
      if (mounted.current) setItemNote((e && e.message) || String(e))
    } finally {
      if (mounted.current) setItemBusy(false)
      load().catch(() => { /* keep the current view */ })
    }
  }
  const onRemove = (keys, title) => {
    if (!window.confirm(`Leave "${title || 'this item'}" out of the estimate fill and the material list?\n\n` +
      'The document itself is not changed. You can put it back from "Removed".')) return
    changeItems(keys, true)
  }
  const onRestore = (key) => changeItems([key], false)

  // After a delete the customer may have nothing left (404): show that, stop waiting.
  const onLoadError = useCallback((e) => {
    if (!mounted.current) return
    if (e && e.status === 404 && deletedRef.current.size) {
      waitRef.current = null
      setWaiting(null)
      setGone(true)
      return
    }
    setTick((n) => n + 1)
  }, [])

  useEffect(() => {
    mounted.current = true
    setD(null)
    setError(null)
    setGone(false)
    load().catch((e) => {
      if (!mounted.current) return
      setError(e && e.status === 404 ? 'This customer has no vendor documents any more.'
        : (e && e.message) || String(e))
    })
    return () => { mounted.current = false }
  }, [load])

  // Refresh while a document is being read, an automatic list sync is on its way or
  // sending (customerPageNeedsRefresh, F-80), or a manual send / the list rebuild after a
  // delete is pending (until the worker records it: fieldpulse.updated_at changes).
  const reading = customerPageNeedsRefresh(d)
  useEffect(() => {
    if (!d || gone || (!reading && !waiting)) return undefined
    const t = setTimeout(() => {
      load().then((data) => {
        const w = waitRef.current
        if (!data || !w || !mounted.current) return // stale: the newer load drives the next step
        const fp = isObj(data.fieldpulse) ? data.fieldpulse : {}
        w.polls += 1
        if (fp.updated_at !== w.since && fp.raw_status !== 'sending') {
          waitRef.current = null
          setWaiting(null)
          if (w.kind === 'send') {
            setSendNote(fp.status === 'attention' ? 'Finished with a problem (see above).'
              : `Done: ${listStatusLabel(fp.status)}.`)
          }
        } else if (w.polls >= SEND_POLL_MAX) {
          waitRef.current = null
          setWaiting(null)
          if (w.kind === 'send') setSendNote('Still waiting for the worker. Refresh this page in a minute.')
        }
      }).catch(onLoadError)
    }, waiting ? SEND_POLL_MS : REFRESH_MS)
    return () => clearTimeout(t)
  }, [d, gone, reading, waiting, load, onLoadError, tick])

  const onDeleteDocument = async (doc) => {
    if (!d || deletingId || isAdmin === false || !isObj(doc) || !canDeleteDocument(doc)) return
    if (!window.confirm(deleteDocumentPrompt(str(doc.filename), str(d.customer_name)))) return
    setDeletingId(doc.id)
    setRowErrors((m) => ({ ...m, [doc.id]: null }))
    const since = isObj(d.fieldpulse) ? d.fieldpulse.updated_at : null
    try {
      const out = await deleteDocument(doc.id)
      if (!mounted.current) return
      deletedRef.current.add(doc.id)
      loadSeq.current += 1 // any load started before the delete is now stale
      setD((cur) => (isObj(cur) && Array.isArray(cur.documents)
        ? { ...cur, documents: cur.documents.filter((x) => !(isObj(x) && x.id === doc.id)) } : cur))
      // The server queued the vendor list rebuild: poll until it is recorded (a pending
      // manual send already waits for the same change).
      if (out && out.materials === 'queued' && !waitRef.current) {
        waitRef.current = { since, polls: 0, kind: 'list' }
        setWaiting('list')
      }
      load().catch(onLoadError)
    } catch (e) {
      if (!mounted.current) return
      setRowErrors((m) => ({ ...m, [doc.id]: (e && e.message) || String(e) }))
      load().catch(() => { /* keep the current view */ })
    } finally {
      if (mounted.current) setDeletingId(null)
    }
  }

  const onSend = async () => {
    if (!d || sending || isAdmin === false) return
    const ok = window.confirm(
      'Send the combined vendor material list to FieldPulse?\n\n' +
      `Customer: ${str(d.customer_name) || customerId}\n` +
      `${count(d.preview && d.preview.line_count) ?? 0} line(s).\n\n` +
      'It creates (or replaces) the "Vendor materials" list the app made for this customer. ' +
      "The worker's write mode still decides: in a dry run nothing is sent.",
    )
    if (!ok) return
    waitRef.current = null // the send's own wait replaces a pending list-rebuild wait
    setWaiting('send')
    setSendNote('Queued. Waiting for the worker…')
    try {
      await requestVendorListSend(customerId)
      waitRef.current = { since: isObj(d.fieldpulse) ? d.fieldpulse.updated_at : null, polls: 0, kind: 'send' }
      setTick((n) => n + 1)
    } catch (e) {
      if (!mounted.current) return
      waitRef.current = null
      setWaiting(null)
      setSendNote((e && e.message) || String(e))
    }
  }

  return (
    <section className="screen screen-admin screen-documents">
      <header className="topbar doc-cust-top">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <span className="topbar-eyebrow">Vendor documents</span>
          <h2 className="topbar-title">{(d && str(d.customer_name)) || `Customer #${customerId}`}</h2>
        </div>
      </header>
      <div className="admin-body">
        {error && (
          <div className="state error">
            <p><strong>Couldn&rsquo;t load this customer.</strong></p>
            <p className="state-detail">{error}</p>
            <Btn icon={RotateCw} className="btn btn-secondary" onClick={() => {
              setError(null)
              load().catch((e) => setError((e && e.message) || String(e)))
            }}>Retry</Btn>
          </div>
        )}
        {!error && gone && (
          <div className="state">
            <p><strong>No vendor documents left for this customer.</strong></p>
            <p className="state-detail">
              The last one was deleted. Anything already sent to FieldPulse stays there.
            </p>
            <Btn icon={ArrowLeft} className="btn btn-secondary" onClick={onBack}>Back to vendor documents</Btn>
          </div>
        )}
        {!error && !gone && !d && <div className="state loading">Loading…</div>}
        {!error && !gone && d && (
          <DocumentCustomerBody d={d} onOpenDocument={onOpenDocument} fill={fill}
            onRemove={onRemove} onRestore={onRestore} itemBusy={itemBusy} itemNote={itemNote}
            onUpload={() => onUpload(d.customer)} onSend={onSend} sending={sending} sendNote={sendNote}
            onDeleteDocument={onDeleteDocument} deletingId={deletingId} rowErrors={rowErrors}
            isAdmin={isAdmin}
            onRefresh={() => load().catch(onLoadError)} />
        )}
      </div>
    </section>
  )
}
