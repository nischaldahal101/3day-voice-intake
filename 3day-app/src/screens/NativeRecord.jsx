// iOS chunk C: the Record tab + "Unsent recordings" list when the native VoiceRecorder plugin is
// available (nativeRecorder.available()). Never rendered on the web or in an older app build.
// All plugin access goes through lib/nativeRecorder.js.
import { useCallback, useEffect, useRef, useState } from 'react'
import { CheckCircle2, Mic, Pause, Play, Square, Trash2, Upload } from 'lucide-react'
import nativeRecorder, { recorderErrorMessage, stoppedOutside } from '../lib/nativeRecorder.js'
import { Btn, Icon } from './ui.jsx'
import {
  QUICK_LABEL, TRANSCRIPT_ONLY, otherKindNote, otherUnsentNote, recordingTarget, splitUnsent, targetName,
} from '../lib/quickRecord.js'

export function fmtDuration(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const ss = String(s % 60).padStart(2, '0')
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${ss}`
  return `${m}:${ss}`
}

export function fmtBytes(bytes) {
  if (!Number.isFinite(bytes)) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function customerName(c) {
  if (!c) return null
  return c.display_name || `${c.first_name || ''} ${c.last_name || ''}`.trim() || null
}

function fmtWhen(iso) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

// F-235: a recording of the other kind (quick vs consultation) on this screen: a plain line + a
// link to its own screen, never a Submit here.
function OtherKind({ note, onOpenKind }) {
  if (!note) return null
  return (
    <div className="other-kind" role="status">
      <p className="other-kind-text">{note.text}</p>
      {onOpenKind && (
        <button type="button" className="btn btn-secondary other-kind-link"
          onClick={() => onOpenKind(note.target)}>{note.action}</button>
      )}
    </div>
  )
}

// The other kind's unsent recordings: one muted line + a link (Quick record screen → New
// Consultation = pick a customer; a consultation screen → Quick record).
function OtherUnsent({ note, screenMode, onOpenKind }) {
  return (
    <>
      <p className="unsent-other">{note.text}</p>
      {onOpenKind && (
        <button type="button" className="btn btn-tertiary unsent-other-link"
          onClick={() => onOpenKind({ customer: null, mode: screenMode ? null : TRANSCRIPT_ONLY })}>
          {note.action}
        </button>
      )}
    </>
  )
}

const DISCARD_PROMPT = 'Delete this recording from the phone? It has not been sent. This cannot be undone.'

// A round icon button with a short caption under it (the caption is not part of the button name).
function RoundControl({ icon, label, caption, tone = 'primary', onClick, disabled }) {
  return (
    <div className="rec-control">
      <button type="button" className={`round-ctl round-ctl-${tone}`} onClick={onClick} disabled={disabled}
        aria-label={label}>
        <Icon icon={icon} />
      </button>
      <span className="rec-control-caption" aria-hidden="true">{caption}</span>
    </div>
  )
}

// The Record tab. `ready` = {id, size, durationSec, customer, mode} once stopped (lifted to Capture
// for Submit). The timer is the native elapsed time (JS timers freeze in the background).
// `mode` transcript_only = Quick record: the recording is stored as one (lib/quickRecord.js), so
// its Submit stays transcript only even from another screen or after a restart.
export function NativeRecordZone({ customer, mode = null, ready, onReadyChange, onStopped, onOpenKind }) {
  const [st, setSt] = useState(null)           // last status() answer
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const prevState = useRef(null)

  const markReady = useCallback(async (id, fallback) => {
    // Fill size/duration/customer from the stored record (also used after the 4 h auto-stop).
    try {
      const list = await nativeRecorder.pending()
      const rec = list.find((r) => r.id === id)
      if (rec) {
        onReadyChange({ id, size: rec.size, durationSec: rec.durationSec,
          customer: rec.mode ? null : (rec.customer || fallback || null), mode: rec.mode || null })
        return
      }
    } catch (_) { /* fall through */ }
    onReadyChange(null)
  }, [onReadyChange])

  const poll = useCallback(async () => {
    let s
    try { s = await nativeRecorder.status() } catch (_) { return }
    const was = prevState.current
    prevState.current = s.state
    setSt(s)
    // Stopped without our Stop button (4 h auto-stop, or Stop on the lock screen / Dynamic Island,
    // also while this page was frozen in the background): show it as ready. A stop this screen
    // never saw live still lands in "Unsent recordings" (pending()).
    const outside = stoppedOutside(was, s)
    if (outside) {
      await markReady(outside)
      if (onStopped) onStopped()
    }
  }, [markReady, onStopped])

  useEffect(() => {
    poll()
    const t = setInterval(poll, 1000)
    const onVis = () => { if (document.visibilityState === 'visible') poll() }
    document.addEventListener('visibilitychange', onVis)
    return () => { clearInterval(t); document.removeEventListener('visibilitychange', onVis) }
  }, [poll])

  async function start() {
    setError(null)
    setBusy(true)
    try {
      await nativeRecorder.start(customer, mode)
      await poll()
    } catch (e) {
      setError(recorderErrorMessage(e))
    } finally {
      setBusy(false)
    }
  }

  async function stop() {
    setError(null)
    setBusy(true)
    // The live recording's own target (status() reads a Quick record back as mode, no customer).
    const recMode = st ? (st.mode || null) : mode
    const recCustomer = recMode ? null : ((st && st.customer) || customer)
    try {
      const res = await nativeRecorder.stop()
      onReadyChange({ id: res.id, size: res.size, durationSec: res.durationSec, customer: recCustomer,
        mode: recMode })
      if (onStopped) onStopped()
    } catch (e) {
      setError(recorderErrorMessage(e))
      // F-191: e.g. STITCH_FAILED: the recording is no longer live, so refresh "Unsent recordings"
      // (it is listed there with Submit, which stitches again before uploading).
      if (onStopped) onStopped()
    } finally {
      setBusy(false)
      poll()
    }
  }

  async function pause() {
    setError(null)
    setBusy(true)
    try { await nativeRecorder.pause() } catch (e) { setError(recorderErrorMessage(e)) }
    setBusy(false)
    poll()
  }

  async function resume() {
    setError(null)
    setBusy(true)
    try { await nativeRecorder.resume() } catch (e) { setError(recorderErrorMessage(e)) }
    setBusy(false)
    poll()
  }

  async function discardReady() {
    if (!ready || !window.confirm(DISCARD_PROMPT)) return
    setBusy(true)
    try {
      await nativeRecorder.discard(ready.id)
      onReadyChange(null)
    } catch (e) {
      setError(recorderErrorMessage(e))
    } finally {
      setBusy(false)
    }
  }

  const state = st ? st.state : null
  const live = state === 'recording' || state === 'interrupted' || state === 'paused'
  const forName = live ? targetName(st.customer, st.mode) : null
  const otherCustomer = forName && forName !== targetName(customer, mode)
  const liveOther = live ? otherKindNote({ mode: st.mode || null, customer: st.customer || null }, mode) : null
  const readyOther = state === 'idle' && ready ? otherKindNote(ready, mode) : null

  return (
    <div className="record-zone">
      {state === null && <p className="record-hint">Checking the recorder…</p>}

      {state === 'idle' && !ready && (
        <>
          <p className="record-hint">
            Keeps recording when the phone is locked or you switch apps. Up to 4 hours.
          </p>
          <button className="record-btn" onClick={start} disabled={busy} aria-label="Start recording">
            <Icon icon={Mic} className="record-btn-mic" />
          </button>
          <p className="record-cta">Tap to record</p>
        </>
      )}

      {live && (
        <>
          {otherCustomer && <p className="record-hint">Recording for <strong>{forName}</strong></p>}
          {state === 'recording' && <p className="record-hint">Recording. You can lock the phone.</p>}
          {state === 'paused' && <p className="record-paused" role="status">Paused. Tap Resume to keep recording.</p>}
          {state === 'interrupted' && (
            <p className="record-paused" role="status">
              Recording paused (call or another app). Tap Resume.
            </p>
          )}
          <p className={`record-timer ${state === 'recording' ? 'is-live' : ''}`} aria-live="off">
            {fmtDuration(st.elapsedSec)}
          </p>
          {/* C2b: round icon controls, Voice Memos style (caption under each; aria-label on the button). */}
          <div className="rec-controls">
            {state === 'recording' ? (
              <RoundControl icon={Pause} label="Pause recording" caption="Pause" onClick={pause} disabled={busy} />
            ) : (
              <RoundControl icon={Play} label="Resume recording" caption="Resume" onClick={resume} disabled={busy} />
            )}
            <RoundControl icon={Square} label="Stop recording" caption="Stop" tone="stop" onClick={stop} disabled={busy} />
          </div>
          <OtherKind note={liveOther} onOpenKind={onOpenKind} />
        </>
      )}

      {state === 'stopping' && <p className="record-hint" role="status">Saving the recording…</p>}

      {state === 'idle' && ready && (
        <div className="record-done">
          <div className="record-done-badge" aria-hidden><Icon icon={CheckCircle2} /></div>
          <p className="record-done-title">Recording ready</p>
          <p className="record-done-meta">{fmtDuration(ready.durationSec)} · {fmtBytes(ready.size)}</p>
          {!readyOther && targetName(ready.customer, ready.mode) && targetName(ready.customer, ready.mode) !== targetName(customer, mode) && (
            <p className="record-done-meta">For {targetName(ready.customer, ready.mode)}</p>
          )}
          <OtherKind note={readyOther} onOpenKind={onOpenKind} />
          <Btn icon={Trash2} className="btn btn-tertiary" onClick={discardReady} disabled={busy}>
            Delete and re-record
          </Btn>
        </div>
      )}

      {error && <div className="record-error" role="alert">{error}</div>}
    </div>
  )
}

// "Unsent recordings" on this phone (everything not yet discarded, i.e. no job confirmed),
// except the one shown as ready. Submit sends it for the customer it was recorded for.
// F-235 / UI-37: only this screen's kind (`mode` transcript_only = Quick record screen) is listed;
// the other kind is one muted line + a link to its screen (onOpenKind).
export function UnsentRecordings({ excludeId, refreshKey, currentCustomer, mode = null, onSubmit, onOpenKind }) {
  const [items, setItems] = useState(null)
  const [error, setError] = useState(null)
  const [busyId, setBusyId] = useState(null)

  const load = useCallback(async () => {
    try {
      setItems(await nativeRecorder.pending())
    } catch (e) {
      setError(recorderErrorMessage(e))
    }
  }, [])

  useEffect(() => { load() }, [load, refreshKey])

  async function discard(rec) {
    if (!window.confirm(DISCARD_PROMPT)) return
    setBusyId(rec.id)
    setError(null)
    try { await nativeRecorder.discard(rec.id) } catch (e) { setError(recorderErrorMessage(e)) }
    setBusyId(null)
    load()
  }

  const { mine, others } = splitUnsent((items || []).filter((r) => r.id !== excludeId), mode)
  const shown = mine
  const note = otherUnsentNote(others.length, mode)
  if (!shown.length && !note && !error) return null
  if (!shown.length && !error) {
    return (
      <div className="unsent unsent-other-only">
        <OtherUnsent note={note} screenMode={mode} onOpenKind={onOpenKind} />
      </div>
    )
  }

  return (
    <div className="unsent" aria-label="Unsent recordings">
      <p className="unsent-title"><Icon icon={Mic} /> Unsent recordings on this phone</p>
      <ul className="unsent-list">
        {shown.map((rec) => {
          const name = rec.mode ? QUICK_LABEL
            : customerName(rec.customer) || customerName(currentCustomer) || 'No customer'
          // state 'recording' = not stitched yet (e.g. STITCH_FAILED): Submit stitches first (F-191).
          const unstitched = rec.state === 'recording'
          const empty = !unstitched && !(rec.size > 0)
          return (
            <li key={rec.id} className="unsent-row">
              <p className="unsent-text">
                <strong className="unsent-name">{name}</strong>
                <span className="unsent-meta">{fmtWhen(rec.created_at)} · {fmtDuration(rec.durationSec)}</span>
                {!empty && rec.lostSegments > 0 && <span className="unsent-note"> Part of it couldn&rsquo;t be recovered.</span>}
                {empty && <span className="unsent-note"> No audio could be recovered.</span>}
                {unstitched && <span className="unsent-note"> Not saved as one file yet; Submit tries again.</span>}
              </p>
              <div className="unsent-actions">
                <Btn icon={Trash2} className="btn btn-tertiary" disabled={busyId === rec.id}
                  onClick={() => discard(rec)}>Discard</Btn>
                {!empty && (
                  <Btn icon={Upload} className="btn btn-secondary" disabled={busyId === rec.id}
                    onClick={() => onSubmit({
                      nativeRecording: { id: rec.id, size: rec.size },
                      ...recordingTarget(rec, currentCustomer),
                    })}>{rec.mode ? 'Get transcript' : 'Submit'}</Btn>
                )}
              </div>
            </li>
          )
        })}
      </ul>
      {note && (
        <div className="unsent-other-row">
          <OtherUnsent note={note} screenMode={mode} onOpenKind={onOpenKind} />
        </div>
      )}
      {error && <div className="record-error" role="alert">{error}</div>}
    </div>
  )
}
