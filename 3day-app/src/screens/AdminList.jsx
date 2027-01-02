import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { deleteAdminConsultation, fetchAdminConsultations, renameConsultation } from '../lib/api.js'
import {
  FP_FILTERS, FP_LABEL, SOURCE_LABEL, canDeleteConsultation, deleteConsultationPrompt, fmtDateTime, str,
} from '../lib/admin.js'
import { Pencil, RefreshCw, RotateCw } from 'lucide-react'
import { BackButton, Btn, DateSections, ListEnd, SwipeRow } from './ui.jsx'
import { useInfiniteList } from '../lib/useInfiniteList.js'
import { TITLE_MAX, planRename, quickTitle, renameActionLabel, renameErrorText } from '../lib/quickRecord.js'

function fpLabel(item, labels) {
  return (labels && str(labels[item.fieldpulse_status])) ||
    FP_LABEL[item.fieldpulse_status] || str(item.fieldpulse_status) || 'Unknown'
}

function cssToken(s) {
  return String(s || '').replace(/[^a-z_]/g, '')
}

// UI-67: "Rename Quick Record" for a quick record row swiped RIGHT. ONE native modal <dialog>,
// rendered once outside the rows (a list refresh can't unmount it), with its own copy of the row's
// id + name. open(row) runs inside the tap: state is flushed, showModal(), then the field is focused
// + selected synchronously so the iOS keyboard opens. Return / Save saves (lib/quickRecord.js
// planRename: unchanged = close without a request; checkTitle errors under the field), Escape /
// Cancel closes, a backdrop tap does nothing. While saving: "Saving…", the field read-only, Cancel
// and Escape blocked. A failed save keeps the typed text, shows renameErrorText under the field
// (role=alert, cleared on typing) and refocuses it. onClosed({id, renamed, gone, unsure}) after it
// closed (unsure = a save failed without a clear answer, e.g. the 15 s timeout of UI-68: the server
// may have saved it, so the list refreshes). Every open() is a new session (F-240): a late reply of a
// session that was closed / replaced never touches the dialog now open; its result still reaches the
// list (onClosed with late: true). The dialog's height follows the visual viewport (UI-71: above the
// iOS keyboard it scrolls inside, so the buttons stay reachable).
const RenameDialog = forwardRef(function RenameDialog({ onClosed }, ref) {
  const dlg = useRef(null)
  const input = useRef(null)
  const target = useRef(null) // { id, title } of the row being renamed
  const gone = useRef(false)  // the server said 404 at least once
  const unsure = useRef(false) // a save failed without a clear answer (timeout / network)
  const session = useRef(0)    // bumped by every open(): replies of older sessions are late
  const errorRef = useRef(null)
  const savingRef = useRef(false)
  const done = useRef(true)   // onClosed already called for this opening
  const mounted = useRef(true)
  const [value, setValue] = useState('')
  const [hasName, setHasName] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])

  useImperativeHandle(ref, () => ({
    open(row) {
      const el = dlg.current
      if (!el || el.open || !row || !row.id) return
      const title = typeof row.title === 'string' ? row.title.trim() : ''
      session.current += 1
      target.current = { id: row.id, title }
      gone.current = false
      unsure.current = false
      savingRef.current = false
      done.current = false
      flushSync(() => { setValue(title); setHasName(!!title); setError(null); setSaving(false) })
      try { el.showModal() } catch (_) { el.setAttribute('open', '') }
      const f = input.current
      if (f) { f.focus(); f.select() }
    },
  }), [])

  // Closes once per opening (also when the browser closed it by itself, e.g. Chrome's repeated Escape).
  const finish = (renamed = null) => {
    if (done.current) return
    done.current = true
    const el = dlg.current
    const t = target.current
    if (el && el.open) { try { el.close() } catch (_) { el.removeAttribute('open') } }
    if (t && onClosed) onClosed({ id: t.id, renamed, gone: gone.current && !renamed, unsure: unsure.current && !renamed })
  }
  const cancel = () => { if (!savingRef.current) finish() }
  const save = async () => {
    const t = target.current
    if (savingRef.current || !t) return
    const plan = planRename(t.title, value)
    if (plan.same) { finish(); return }
    if (plan.error) { setError(plan.error); if (input.current) input.current.focus(); return }
    const mine = session.current
    savingRef.current = true
    setSaving(true)
    setError(null)
    let failed = null
    let renamed = null
    let isGone = false
    let isUnsure = false
    try {
      const out = await renameConsultation(t.id, plan.title)
      renamed = (out && typeof out.title === 'string' && out.title.trim()) || plan.title
    } catch (e) {
      if (e && Number(e.status) === 404) isGone = true
      else if (!(e && Number(e.status) > 0)) isUnsure = true // timeout / no answer
      failed = renameErrorText(e)
    }
    if (!mounted.current) return
    if (mine !== session.current) {
      // F-240: this session was closed and another one opened meanwhile: leave that one alone.
      if (onClosed) onClosed({ id: t.id, renamed, gone: isGone && !renamed, late: true })
      return
    }
    if (isGone) gone.current = true
    if (isUnsure) unsure.current = true
    savingRef.current = false
    setSaving(false)
    if (renamed) { finish(renamed); return }
    if (dlg.current && !dlg.current.open) { finish(); return } // closed by the browser meanwhile
    setError(failed)
    if (input.current) input.current.focus()
  }

  // UI-71: while open, cap the height at the visual viewport (the part above the iOS keyboard).
  useEffect(() => {
    const vv = typeof window !== 'undefined' ? window.visualViewport : null
    const el = dlg.current
    if (!vv || !el) return undefined
    const fit = () => {
      if (!el.open) return
      const top = el.getBoundingClientRect().top
      const room = Math.floor(vv.height + vv.offsetTop - Math.max(0, top) - 12)
      el.style.setProperty('--rename-room', `${Math.max(160, room)}px`)
    }
    vv.addEventListener('resize', fit)
    vv.addEventListener('scroll', fit)
    const mo = typeof MutationObserver === 'function' ? new MutationObserver(fit) : null
    if (mo) mo.observe(el, { attributes: true, attributeFilter: ['open'] })
    return () => {
      vv.removeEventListener('resize', fit)
      vv.removeEventListener('scroll', fit)
      if (mo) mo.disconnect()
    }
  }, [])
  // The error and the buttons under it stay in view inside the scrolling dialog.
  useEffect(() => {
    if (!error || !errorRef.current) return
    try { errorRef.current.scrollIntoView({ block: 'nearest' }) } catch (_) { /* old browsers */ }
  }, [error])

  return (
    <dialog ref={dlg} className="rename-dialog" aria-labelledby="rename-dialog-title"
      onCancel={(e) => { e.preventDefault(); cancel() }}
      onClose={() => { if (!savingRef.current) finish() }}
      // A backdrop tap does nothing (it lands on the <dialog> itself): keep the field focused.
      onClick={(e) => { if (e.target === dlg.current && input.current) input.current.focus() }}>
      <form onSubmit={(e) => { e.preventDefault(); save() }} noValidate>
        <h2 id="rename-dialog-title" className="rename-dialog-title">Rename Quick Record</h2>
        <label htmlFor="rename-dialog-input" className="rename-dialog-label">Name</label>
        <input id="rename-dialog-input" ref={input} className="quick-rename-input" type="text"
          value={value} placeholder={hasName ? undefined : 'Quick record'}
          maxLength={TITLE_MAX + 20} autoComplete="off" enterKeyHint="done"
          aria-invalid={error ? 'true' : undefined}
          aria-describedby={error ? 'rename-dialog-error' : undefined}
          readOnly={saving} aria-busy={saving ? 'true' : undefined}
          onChange={(e) => { setValue(e.target.value); if (error) setError(null) }} />
        {error && <p id="rename-dialog-error" ref={errorRef} className="admin-note is-error quick-rename-error" role="alert">{error}</p>}
        <div className="rename-dialog-actions">
          <button type="button" className="btn btn-secondary" onClick={cancel}
            aria-disabled={saving ? 'true' : undefined}>Cancel</button>
          <button type="submit" className="btn btn-primary" aria-disabled={saving ? 'true' : undefined}>
            {saving ? 'Saving…' : 'Save'}
          </button>
        </div>
      </form>
    </dialog>
  )
})

// UI-69: focus moved back by the app (VoiceOver / keyboard users land here) without the lasting
// focus ring: data-quiet-focus hides it until the next key press on it or until it loses focus.
function quietFocus(el) {
  if (!el) return
  const clear = () => {
    el.removeAttribute('data-quiet-focus')
    el.removeEventListener('blur', clear)
    el.removeEventListener('keydown', clear)
  }
  el.setAttribute('data-quiet-focus', '')
  el.addEventListener('blur', clear)
  el.addEventListener('keydown', clear)
  try { el.focus({ preventScroll: true }) } catch (_) { el.focus() }
  if (typeof document !== 'undefined' && document.activeElement !== el) clear()
}

function cssEscape(v) {
  const s = String(v)
  return typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(s) : s.replace(/["\\]/g, '\\$&')
}

// Every consultation, newest first (the one "Consultations" list). Search by customer name,
// filter by FieldPulse status; continuous scrolling (lib/useInfiniteList.js: 50 rows at a time,
// under sticky day headers). Swipe a row left to delete it (same rule, confirm and API call as
// AdminDetail's Delete; onDeleted = App's forgetDeletedJob). Swipe a QUICK RECORD row right to rename
// it (UI-67, any signed-in user, also where Delete isn't allowed): RenameDialog, then the row shows
// the new name at once (list.updateItem + a refresh), a short highlight, "Renamed to X." announced,
// focus back on the row (on the heading when the row is gone). VoiceOver / keyboard: the detail's pencil. Coming back from a row restores the
// search, the filter, the rows loaded and the scroll position (`initial` = what open() handed App).
export default function AdminList({ onBack, onOpen, initial, isAdmin = null, onDeleted = null }) {
  const [q, setQ] = useState((initial && initial.q) || '')
  const [fp, setFp] = useState((initial && initial.fp) || '')
  const debounced = useRef(null)
  const [query, setQuery] = useState(q)
  const [deleteNote, setDeleteNote] = useState(null)
  const mounted = useRef(true)
  const sectionRef = useRef(null)
  const headingRef = useRef(null)
  const renameRef = useRef(null)
  const flashTimer = useRef(null)
  const announceTimer = useRef(null)
  const [flashId, setFlashId] = useState(null)
  const [announce, setAnnounce] = useState('')
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; clearTimeout(flashTimer.current); clearTimeout(announceTimer.current) }
  }, [])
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
    if (!window.confirm(deleteConsultationPrompt(it.transcript_only ? quickTitle(it) : it.customer_name, it.created_at))) return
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

  // After the rename dialog closed: show the new name at once (then refresh without moving the page),
  // or, when the record is gone (404), drop the row + refresh. Focus: the row, else the heading.
  const onRenameClosed = ({ id, renamed, gone, unsure, late }) => {
    if (!mounted.current) return
    if (late) { // F-240: a reply that came after its dialog was replaced: the list only
      if (renamed) list.updateItem(id, { title: renamed })
      else if (gone) list.removeItem(id)
      list.reload()
      return
    }
    if (renamed) {
      list.updateItem(id, { title: renamed })
      list.reload()
      clearTimeout(flashTimer.current)
      setFlashId(id)
      flashTimer.current = setTimeout(() => { if (mounted.current) setFlashId(null) }, 1600)
      clearTimeout(announceTimer.current)
      setAnnounce('')
      announceTimer.current = setTimeout(() => { if (mounted.current) setAnnounce(`Renamed to ${renamed}.`) }, 50)
    } else if (gone) {
      list.removeItem(id)
      list.reload()
    } else if (unsure) {
      list.reload() // UI-68: a timed-out save may have reached the server
    }
    const raf = typeof requestAnimationFrame === 'function' ? requestAnimationFrame : (f) => setTimeout(f, 0)
    raf(() => {
      if (!mounted.current) return
      const row = sectionRef.current && sectionRef.current.querySelector(`[data-row-id="${cssEscape(id)}"]`)
      quietFocus(row || headingRef.current)
    })
  }

  return (
    <section className="screen screen-admin" ref={sectionRef}>
      <header className="topbar">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <span className="topbar-eyebrow">Newest first</span>
          <h2 className="topbar-title" ref={headingRef} tabIndex={-1}>Consultations</h2>
        </div>
      </header>

      <div className="admin-tools">
        <input
          className="search-input"
          type="search"
          placeholder="Search by name"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          aria-label="Search by customer or quick record name"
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
                  deleteLabel={`Delete consultation: ${it.transcript_only ? quickTitle(it) : (str(it.customer_name) || 'No customer')}, ${fmtDateTime(it.created_at) || 'unknown date'}`}
                  onDelete={() => deleteRow(it)}
                  leading={it.transcript_only ? {
                    text: 'Rename', icon: Pencil,
                    label: renameActionLabel(it, fmtDateTime(it.created_at)),
                    onPress: () => { if (renameRef.current) renameRef.current.open(it) },
                  } : null}>
                <button
                  className={`admin-tr admin-row${it.needs_attention ? ' is-attention' : ''}${it.transcript_only ? ' is-quick' : ''}${flashId === it.id ? ' is-renamed' : ''}`}
                  role="row" data-row-id={it.id}
                  onClick={() => open(it.id)}
                >
                  <span className="admin-td admin-td-date" role="cell">
                    {fmtDateTime(it.created_at) || '—'}
                  </span>
                  <span className="admin-td admin-td-name" role="cell">
                    {it.transcript_only ? (
                      // UI-41 / UI-55: a Quick record row: its own title (UI-64: 2 lines at most; the "No customer"
                      // pill sits with the status), the date muted under it on phones (Date column from 760 px).
                      <>
                        <span className="admin-quick-name">{quickTitle(it)}</span>
                        <span className="admin-sub admin-quick-sub admin-quick-date">{fmtDateTime(it.created_at) || '—'}</span>
                      </>
                    ) : (
                      <>
                        {str(it.customer_name) || <em className="muted">No customer</em>}
                        {str(it.project_type) && it.project_type !== 'unknown' && (
                          <span className="admin-sub"> · {it.project_type}</span>
                        )}
                      </>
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
                    {it.transcript_only && <span className="pill pill-quick">No customer</span>}
                  </span>
                  {it.transcript_only ? <span className="admin-td admin-td-empty" role="cell" /> : (
                  <span className="admin-td" role="cell">
                    <span className={`pill fp-pill fp-${cssToken(it.fieldpulse_status)}`}>
                      {fpLabel(it, data.labels)}
                    </span>
                    {it.manual_send && it.manual_send.status === 'queued' && (
                      <span className="admin-sub"> · send queued</span>
                    )}
                  </span>
                  )}
                  {it.transcript_only ? <span className="admin-td admin-td-empty" role="cell" /> : (
                  <span className="admin-td admin-td-score" role="cell">
                    <span className="admin-cell-label">Close score </span>
                    {typeof it.close_score === 'number' ? `${it.close_score}/10` : '—'}
                  </span>
                  )}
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
      <RenameDialog ref={renameRef} onClosed={onRenameClosed} />
      <span className="visually-hidden" role="status">{announce}</span>
    </section>
  )
}
