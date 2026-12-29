import { useEffect, useMemo, useState } from 'react'
import { fetchDocumentCustomers } from '../lib/api.js'
import { str } from '../lib/admin.js'
import { customerRowNeedsRefresh, customerRowPill, customerRowSummary } from '../lib/documents.js'
import { Plus, RefreshCw, RotateCw } from 'lucide-react'
import { BackButton, Btn, IconButton } from './ui.jsx'

const REFRESH_MS = 5000

// Vendor documents, customer first (stage P2): every customer with documents,
// newest upload first, searchable by name. Refreshes itself every 5 s while any
// customer has a document being read or a FieldPulse list update on its way.
export default function DocumentCustomers({ onBack, onOpenCustomer, onUpload }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [q, setQ] = useState('')
  const [reload, setReload] = useState(0)
  const [loads, setLoads] = useState(0) // finished loads (ok or not): drives auto-refresh

  useEffect(() => {
    let cancelled = false
    fetchDocumentCustomers()
      .then((d) => { if (!cancelled) { setData(d); setError(null) } })
      .catch((e) => { if (!cancelled) setError((e && e.message) || String(e)) })
      .finally(() => { if (!cancelled) setLoads((n) => n + 1) })
    return () => { cancelled = true }
  }, [reload])

  const items = data && Array.isArray(data.items)
    ? data.items.filter((it) => it && typeof it === 'object' && typeof it.customer_id === 'string')
    : null
  const reading = !!items && items.some(customerRowNeedsRefresh)

  useEffect(() => {
    if (!reading) return undefined
    const t = setTimeout(() => setReload((n) => n + 1), REFRESH_MS)
    return () => clearTimeout(t)
  }, [reading, loads])

  const shown = useMemo(() => {
    if (!items) return null
    const needle = q.trim().toLowerCase()
    if (!needle) return items
    return items.filter((it) => (str(it.customer_name) || '').toLowerCase().includes(needle))
  }, [items, q])

  return (
    <section className="screen screen-admin screen-documents screen-doc-customers">
      {/* UI-9 (chunk 2): Upload = round "+" and Refresh = a round icon in the header (Notes / Files);
          the search is the first thing under it. The list still refreshes itself while anything is read.
          UI-18 / F-223: no eyebrow line here (the title says it), and the title never breaks inside a word. */}
      <header className="topbar">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <h2 className="topbar-title">Vendor documents</h2>
        </div>
        <div className="topbar-actions">
          <IconButton icon={RefreshCw} label="Refresh" className="topbar-icon" onClick={() => setReload((n) => n + 1)} />
          <IconButton icon={Plus} label="Upload document" className="topbar-icon is-round" onClick={onUpload} />
        </div>
      </header>

      <div className="admin-tools">
        <input
          className="search-input"
          type="search"
          placeholder="Search customers"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          aria-label="Search customers by name"
        />
      </div>

      <div className="admin-body">
        {error && !items && (
          <div className="state error">
            <p><strong>Couldn&rsquo;t load vendor documents.</strong></p>
            <p className="state-detail">{error}</p>
            <Btn icon={RotateCw} className="btn btn-secondary" onClick={() => setReload((n) => n + 1)}>Retry</Btn>
          </div>
        )}
        {error && items && <p className="admin-note is-error">Refresh failed: {error}</p>}
        {!error && !items && <div className="state loading">Loading…</div>}
        {items && items.length === 0 && (
          <div className="state empty">
            <p className="empty-msg">No vendor documents yet. Upload a quote, order or receipt PDF.</p>
            <Btn icon={Plus} className="btn btn-primary" onClick={onUpload}>Upload document</Btn>
          </div>
        )}
        {shown && items.length > 0 && shown.length === 0 && (
          <p className="admin-note">No customer matches &ldquo;{q}&rdquo;.</p>
        )}
        {shown && shown.length > 0 && (
          <div className="admin-table doc-cust-table" role="table" aria-label="Customers with vendor documents">
            <div className="admin-tr admin-th" role="row">
              <span role="columnheader">Customer</span>
              <span role="columnheader">Documents</span>
              <span role="columnheader">Status</span>
            </div>
            {/* UI-9: "3 documents · Dec 20" + at most ONE pill (documents.customerRowPill). */}
            {shown.map((it) => {
              const pill = customerRowPill(it)
              const sub = customerRowSummary(it)
              return (
                <button
                  key={it.customer_id}
                  className={`admin-tr admin-row${it.fieldpulse_status === 'attention' ? ' is-attention' : ''}`}
                  role="row"
                  onClick={() => onOpenCustomer(it.customer_id)}
                >
                  <span className="admin-td admin-td-name" role="cell">
                    {str(it.customer_name) || <em className="muted">Customer #{it.customer_id}</em>}
                  </span>
                  <span className="admin-td admin-td-date" role="cell">{sub || '\u2014'}</span>
                  <span className="admin-td" role="cell">
                    <span className={pill.className}>{pill.text}</span>
                  </span>
                </button>
              )
            })}
          </div>
        )}
      </div>
    </section>
  )
}
