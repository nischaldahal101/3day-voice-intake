import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ADMIN_ONLY_NOTE, applyCustomerFill, chooseCustomerEstimate, deleteDocument, fetchDocumentCustomer,
  requestCustomerFillCheck, requestVendorListSend, setMaterialItemRemoved, undoCustomerFill,
} from '../lib/api.js'
import { fmtDateTime, isObj, str } from '../lib/admin.js'
import {
  DASH, DOC_STATUS_LABEL, canDeleteDocument, count, customerPageNeedsRefresh, deleteDocumentPrompt,
  docTypeLabel, flagLabel, listStatusLabel, materialListSummary, qtyMeta, shortDocName, textOr, unitPriceText,
} from '../lib/documents.js'
import { FillCard, FillDetails, useEstimateFill } from './FillEstimate.jsx'
import { EMAIL_RE, telHref } from './CustomerProfileCard.jsx'
import { formatCustomerDate, mapsHref } from '../lib/format.js'
import { ArrowLeft, Mail, MapPin, Phone, RefreshCw, RotateCw, Send, Trash2, Undo2, Upload, X } from 'lucide-react'
import { BackButton, Btn, IconButton, ItemRow, ItemRows, RoundLink, Section, SwipeRow } from './ui.jsx'

const REFRESH_MS = 5000
const SEND_POLL_MS = 3000
const SEND_POLL_MAX = 40 // ~2 min waiting for the worker to record the send / list rebuild
// UI-3: one line (the Apply confirm says what changes and that nothing changes before it).
const ONYX_FILL_INTRO = 'Fills the shower and accessories lines from the Onyx orders.'

// O3: every document whose job name doesn't match the customer, as one warning (or null).
// UI-3: shortened, never removed; each document by a short name ("Onyx Collection order · Dec 20",
// from its row on this page), else its file name cut with an ellipsis by CSS (full name on hover / VoiceOver).
function jobNameWarning(list, docs) {
  const w = Array.isArray(list) ? list.filter(isObj) : []
  if (!w.length) return null
  const rows = Array.isArray(docs) ? docs.filter(isObj) : []
  const names = w.map((x) => {
    const n = shortDocName(rows.find((r) => r.id === x.document_id), str(x.filename) || str(x.document_id))
    return n.truncate ? <span className="short-name" title={n.text}>{n.text}</span> : n.text
  })
  return (
    <>
      <strong>Job name doesn&rsquo;t match</strong> on{' '}
      {names.map((n, i) => <span key={i}>{i > 0 ? ', ' : ''}{n}</span>)}. Check {w.length === 1 ? 'it is' : 'they are'} this customer&rsquo;s.
    </>
  )
}

function cssToken(s) {
  return String(s || '').replace(/[^a-z_]/g, '')
}

// UI-2 (2026-12-29): name, company / address as ONE muted line, then round 44 px Call / Email / Map
// links like Contacts (only those with data; ids live in troubleshooting). Same link rules as
// CustomerProfileCard (F-156): extensions never dialled; a phone with no digits or an email that isn't
// one can't be a link, so it stays readable as text in the muted line (nothing is lost).
function CustomerHeader({ customer, fallback }) {
  const c = isObj(customer) ? customer : {}
  const name = str(c.display_name) || `${str(c.first_name) || ''} ${str(c.last_name) || ''}`.trim() || fallback
  const phone = str(c.phone) && str(c.phone).trim()
  const email = str(c.email) && str(c.email).trim()
  const address = str(c.address) && str(c.address).trim()
  const tel = phone ? telHref(phone) : null
  const mail = email && EMAIL_RE.test(email) ? `mailto:${email}` : null
  const map = mapsHref(address)
  const company = str(c.company_name) && str(c.company_name).trim()
  const line = [company && company !== name ? company : null, address, phone && !tel ? phone : null,
    email && !mail ? email : null].filter(Boolean).join(' \u00b7 ')
  return (
    <div className="admin-card cust-head">
      <h2 className="cust-head-name">{name}</h2>
      {line && <p className="cust-head-line">{line}</p>}
      {(tel || mail || map) && (
        <div className="cust-head-actions">
          <RoundLink icon={Phone} href={tel} caption="Call" label={`Call ${phone}`} />
          <RoundLink icon={Mail} href={mail} caption="Email" label={`Email ${email}`} />
          <RoundLink icon={MapPin} href={map} caption="Map" label={`Show ${address} in Maps`} external />
        </div>
      )}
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
        // U1: phone-style rows. The open target is a real <button> (title, vendor · type · date,
        // pills, chevron); Delete is its own button right-aligned at the row's bottom (F-85 kept:
        // same rule, confirm and inline errors), never inside the open target.
        <ul className="doc-rows" aria-label="Documents">
          {list.map((d) => {
            const warns = count(d.warn_count) || 0
            const lines = count(d.line_count)
            const notAdmin = isAdmin === false
            const canDelete = canDeleteDocument(d) && !notAdmin
            const isDeleting = deletingId === d.id
            const name = str(d.filename) || 'Document'
            const meta = [
              str(d.vendor) || 'Vendor not read yet',
              d.status === 'done' ? docTypeLabel(d.document_type) : null,
              fmtDateTime(d.created_at),
            ].filter(Boolean).join(' \u00b7 ')
            return (
              <li key={d.id} className={`doc-row${d.status === 'failed' ? ' is-attention' : ''}`}>
                {/* Swipe left = the same handler as the row's Delete button (confirm, rule, inline error). */}
                <SwipeRow canDelete={canDelete && (!deletingId || isDeleting)} deleteLabel={`Delete ${name}`} onDelete={() => onDelete(d)}>
                <button type="button" className="doc-row-open" onClick={() => onOpen(d.id)}>
                  <span className="doc-row-title">{name}</span>
                  <span className="doc-row-meta">{meta}</span>
                  <span className="doc-row-pills">
                    <span className={`pill job-status status-${cssToken(d.status)}`}>
                      {DOC_STATUS_LABEL[d.status] || str(d.status) || '?'}
                    </span>
                    {d.stuck && <span className="admin-sub">stuck</span>}
                    {lines !== null && <span className="doc-row-count">{lines} line{lines === 1 ? '' : 's'}</span>}
                    {warns > 0 && <span className="pill doc-warn-badge">{warns} warning{warns === 1 ? '' : 's'}</span>}
                  </span>
                </button>
                <div className="doc-row-foot">
                  {!notAdmin && !canDelete && (
                    <span id={`why-${d.id}`} className="doc-delete-why">Still being read. Delete works once it is done or failed.</span>
                  )}
                  <Btn icon={Trash2} type="button" className="btn btn-danger btn-row-delete"
                    disabled={!canDelete || !!deletingId}
                    aria-describedby={!notAdmin && !canDelete ? `why-${d.id}` : undefined}
                    aria-label={`Delete ${name}`}
                    onClick={() => onDelete(d)}>
                    {isDeleting ? 'Deleting…' : 'Delete'}
                  </Btn>
                </div>
                </SwipeRow>
                {errs[d.id] && (
                  <p className="admin-note is-error doc-row-error" role="alert">{errs[d.id]}</p>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

// O3 UI: the "Vendor materials" list and its FieldPulse status in ONE card (it is what Send sends).
// UI-1/UI-2 (2026-12-29): folded by default; the header still shows the count + total and the status
// pill; each line is one phone row (name + price, then "SKU · Qty 2 · description", flags as pills, ✕).
function MaterialList({ preview, fp, onSend, onRefresh, sending, sendNote, isAdmin, onRemove, onRestore,
  itemBusy, itemNote }) {
  const p = isObj(preview) ? preview : {}
  const f = isObj(fp) ? fp : {}
  const notAdmin = isAdmin === false
  const attention = f.status === 'attention'
  const sections = Array.isArray(p.sections) ? p.sections.filter(isObj) : []
  const removed = Array.isArray(p.removed) ? p.removed.filter((r) => isObj(r) && str(r.key)) : []
  return (
    <Section title="Material list" defaultOpen={false} summary={materialListSummary(p)}
      badge={(
        <span className={`pill fp-list fp-list-${cssToken(f.status) || 'not_sent'}`}>
          {listStatusLabel(f.status)}
        </span>
      )}
      actions={(
        <>
          <Btn icon={Send} className="btn btn-primary" onClick={onSend} disabled={sending || notAdmin}>
            {sending ? 'Sending…' : attention ? 'Retry' : 'Send to FieldPulse'}
          </Btn>
          <Btn icon={RefreshCw} className="btn btn-tertiary" onClick={onRefresh}>Refresh</Btn>
        </>
      )}>
      <p className="admin-note">
        Sent to FieldPulse as &ldquo;{str(p.title) || 'Vendor materials'}&rdquo;. Your own lists in FieldPulse are never touched.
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
        const vendor = str(sec.vendor) || 'Other'
        return (
          <div key={si}>
            <h4 className="doc-section-title">{vendor} ({lines.length})</h4>
            <ItemRows label={vendor}>
              {lines.map((l, i) => {
                const flags = Array.isArray(l.flags) ? l.flags.map(flagLabel) : []
                const title = str(l.title) || str(l.sku) || 'Item'
                return (
                  <ItemRow key={i} title={title}
                    amount={unitPriceText(l.unit_price, l.quantity) || <span className="item-row-none">No price</span>}
                    meta={[str(l.title) ? str(l.sku) : null, qtyMeta(l.quantity), str(l.description)]} flags={flags}
                    trailing={onRemove && Array.isArray(l.keys) && l.keys.length > 0 ? (
                      <IconButton icon={X} className="btn btn-tertiary doc-remove" disabled={itemBusy}
                        label={`Remove ${title} from the estimate and list`}
                        onClick={() => onRemove(l.keys, str(l.title))} />
                    ) : null} />
                )
              })}
            </ItemRows>
          </div>
        )
      })}
      {itemNote && <p className="admin-note">{itemNote}</p>}
      {removed.length > 0 && (
        <details className="admin-fold">
          <summary>Removed ({removed.length})</summary>
          <p className="admin-note">Left out of the estimate fill and the material list. The documents are unchanged.</p>
          <ItemRows label="Removed items">
            {removed.map((r) => (
              <ItemRow key={r.key} title={str(r.title) || str(r.sku) || r.key} meta={[str(r.filename)]}
                trailing={onRestore ? (
                  <Btn icon={Undo2} className="btn btn-tertiary" disabled={itemBusy} onClick={() => onRestore(r.key)}
                    aria-label={`Put back ${str(r.title) || str(r.sku) || 'item'}`}>
                    Put back
                  </Btn>
                ) : null} />
            ))}
          </ItemRows>
        </details>
      )}
    </Section>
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
          {/* UI-14: readable (and copyable) here; the header only has the round Call / Email links. */}
          {str(c.phone) && <div className="admin-field"><dt>Phone</dt><dd>{str(c.phone)}</dd></div>}
          {str(c.email) && <div className="admin-field"><dt>Email</dt><dd>{str(c.email)}</dd></div>}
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
      {/* C1b: the estimate first, then the material list (both fold, open by default). */}
      {isObj(d.fill) && fill && (
        <FillCard d={d} busy={fill.busy} note={fill.note} choices={fill.choices} setChoice={fill.setChoice}
          onCheck={fill.onCheck} onChoose={fill.onChoose} onApply={fill.onApply} onUndo={fill.onUndo}
          onRefresh={fill.onRefresh} intro={ONYX_FILL_INTRO}
          blocked={str(d.fill.apply_blocked) || null}
          warning={jobNameWarning(d.job_name_warnings, d.documents)}
          applyNote={notAdmin ? ADMIN_ONLY_NOTE : null} />
      )}
      <MaterialList preview={d.preview} fp={d.fieldpulse} onSend={onSend} onRefresh={onRefresh}
        sending={sending} sendNote={sendNote} isAdmin={isAdmin} onRemove={onRemove} onRestore={onRestore}
        itemBusy={itemBusy} itemNote={itemNote} />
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
