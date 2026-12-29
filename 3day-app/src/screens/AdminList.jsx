import { useEffect, useRef, useState } from 'react'
import { deleteAdminConsultation, fetchAdminConsultations } from '../lib/api.js'
import {
  FP_FILTERS, FP_LABEL, SOURCE_LABEL, canDeleteConsultation, deleteConsultationPrompt, fmtDateTime, str,
} from '../lib/admin.js'
import { RefreshCw, RotateCw } from 'lucide-react'
import { BackButton, Btn, DateSections, ListEnd, SwipeRow } from './ui.jsx'
import { useInfiniteList } from '../lib/useInfiniteList.js'

function fpLabel(item, labels) {
  return (labels && str(labels[item.fieldpulse_status])) ||
    FP_LABEL[item.fieldpulse_status] || str(item.fieldpulse_status) || 'Unknown'
}

function cssToken(s) {
  return String(s || '').replace(/[^a-z_]/g, '')
}

// Every consultation, newest first (the one "Consultations" list). Search by customer name,
// filter by FieldPulse status; continuous scrolling (lib/useInfiniteList.js: 50 rows at a time,
// under sticky day headers). Swipe a row left to delete it (same rule, confirm and API call as
// AdminDetail's Delete; onDeleted = App's forgetDeletedJob). Coming back from a row restores the
// search, the filter, the rows loaded and the scroll position (`initial` = what open() handed App).
export default function AdminList({ onBack, onOpen, initial, isAdmin = null, onDeleted = null }) {
  const [q, setQ] = useState((initial && initial.q) || '')
  const [fp, setFp] = useState((initial && initial.fp) || '')
  const debounced = useRef(null)
  const [query, setQuery] = useState(q)
  const [deleteNote, setDeleteNote] = useState(null)
  const mounted = useRef(true)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  useEffect(() => { setDeleteNote(null) }, [query, fp]) // F-212: a new search / filter clears the note

  // Debounce typing so every keystroke isn't a request.
  useEffect(() => {
    clearTimeout(debounced.current)
    debounced.current = setTimeout(() => setQuery(q.trim()), 300)
    return () => clearTimeout(debounced.current)
  }, [q])

  const list = useInfiniteList(
    ({ offset, limit }) => fetchAdminConsultations({ q: query, fp, offset, limit }),
    [query, fp],
    { restore: initial && Number.isFinite(initial.count) ? { count: initial.count, scrollY: initial.scrollY } : null },
  )
  const { items, meta: data } = list
  const counts = (data && data.counts && typeof data.counts === 'object') ? data.counts : {}
  const open = (id) => onOpen(id, { q, fp, ...list.snapshot() })

  // Swipe Delete: confirm -> DELETE -> drop the row + refresh what is shown. 404 = already gone
  // (same as the detail). 409 / 403 / 429: the server's message above the list; the row closes.
  const deleteRow = async (it) => {
    if (!window.confirm(deleteConsultationPrompt(it.customer_name, it.created_at))) return
    setDeleteNote(null)
    try {
      await deleteAdminConsultation(it.id)
    } catch (e) {
      if (!(e && e.status === 404)) {
        if (mounted.current) {
          setDeleteNote((e && e.message) || String(e))
          list.reload() // e.g. 409: show the current status
        }
        return
      }
    }
    if (onDeleted) onDeleted(it.id)
    if (!mounted.current) return
    list.removeItem(it.id)
    list.reload()
  }

  return (
    <section className="screen screen-admin">
      <header className="topbar">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <span className="topbar-eyebrow">Newest first</span>
          <h2 className="topbar-title">Consultations</h2>
        </div>
      </header>

      <div className="admin-tools">
        <input
          className="search-input"
          type="search"
          placeholder="Search by customer name"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          aria-label="Search by customer name"
        />
        <select
          className="admin-select"
          value={fp}
          onChange={(e) => setFp(e.target.value)}
          aria-label="Filter by FieldPulse status"
        >
          {FP_FILTERS.map(([v, label]) => (
            <option key={v || 'all'} value={v}>
              {label}{counts[v || 'all'] != null ? ` (${counts[v || 'all']})` : ''}
            </option>
          ))}
        </select>
        <Btn icon={RefreshCw} className="btn btn-tertiary admin-refresh" onClick={list.reload}>
          Refresh
        </Btn>
      </div>

      <div className="admin-body">
        {deleteNote && <p className="admin-note is-error" role="alert">Couldn&rsquo;t delete: {deleteNote}</p>}
        {list.error && !items && (
          <div className="state error">
            <p><strong>Couldn&rsquo;t load consultations.</strong></p>
            <p className="state-detail">{list.error}</p>
            <Btn icon={RotateCw} className="btn btn-secondary" onClick={list.reload}>Retry</Btn>
          </div>
        )}
        {list.error && items && <p className="admin-note is-error">Refresh failed: {list.error}</p>}
        {!list.error && !items && <div className="state loading">Loading…</div>}
        {items && items.length === 0 && (
          <div className="state empty"><p className="empty-msg">No consultations match.</p></div>
        )}
        {items && items.length > 0 && (
          <>
            <div className="admin-table" role="table" aria-label="Consultations">
              <div className="admin-tr admin-th" role="row">
                <span role="columnheader">Date</span>
                <span role="columnheader">Customer</span>
                <span role="columnheader">Source</span>
                <span role="columnheader">Job</span>
                <span role="columnheader">FieldPulse</span>
                <span role="columnheader">Close</span>
              </div>
              <DateSections items={items} dateOf={(it) => it.created_at} renderRow={(it) => (
                <SwipeRow key={it.id} canDelete={canDeleteConsultation(it.status, isAdmin)}
                  deleteLabel={`Delete consultation: ${str(it.customer_name) || 'No customer'}, ${fmtDateTime(it.created_at) || 'unknown date'}`}
                  onDelete={() => deleteRow(it)}>
                <button
                  className={`admin-tr admin-row${it.needs_attention ? ' is-attention' : ''}`}
                  role="row"
                  onClick={() => open(it.id)}
                >
                  <span className="admin-td admin-td-date" role="cell">
                    {fmtDateTime(it.created_at) || '—'}
                  </span>
                  <span className="admin-td admin-td-name" role="cell">
                    {str(it.customer_name) || <em className="muted">No customer</em>}
                    {str(it.project_type) && it.project_type !== 'unknown' && (
                      <span className="admin-sub"> · {it.project_type}</span>
                    )}
                  </span>
                  <span className="admin-td" role="cell">
                    <span className="admin-cell-label">Source </span>
                    {SOURCE_LABEL[it.source] || str(it.source) || '—'}
                  </span>
                  <span className="admin-td" role="cell">
                    <span className={`pill job-status status-${cssToken(it.status)}`}>
                      {str(it.status) || '?'}
                    </span>
                  </span>
                  <span className="admin-td" role="cell">
                    <span className={`pill fp-pill fp-${cssToken(it.fieldpulse_status)}`}>
                      {fpLabel(it, data.labels)}
                    </span>
                    {it.manual_send && it.manual_send.status === 'queued' && (
                      <span className="admin-sub"> · send queued</span>
                    )}
                  </span>
                  <span className="admin-td admin-td-score" role="cell">
                    <span className="admin-cell-label">Close score </span>
                    {typeof it.close_score === 'number' ? `${it.close_score}/10` : '—'}
                  </span>
                </button>
                </SwipeRow>
              )} />
            </div>
            <ListEnd list={list} one="consultation" many="consultations" />
            {data.truncated && (
              <p className="admin-note">
                Showing the newest {data.scan_limit} consultations. Older ones are still in the
                database.
              </p>
            )}
          </>
        )}
      </div>
    </section>
  )
}
