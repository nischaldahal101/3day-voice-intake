import { useEffect, useRef, useState } from 'react'
import CustomerProfileCard from './CustomerProfileCard.jsx'
import { CheckCircle2, Mic, Upload } from 'lucide-react'
import { BackButton, Icon } from './ui.jsx'
import nativeRecorder from '../lib/nativeRecorder.js'
import { NativeRecordZone, UnsentRecordings } from './NativeRecord.jsx'
import { TRANSCRIPT_ONLY, recordingTarget, sameKind } from '../lib/quickRecord.js'

function pickMimeType() {
  if (typeof MediaRecorder === 'undefined') return ''
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/mp4',
    'audio/ogg;codecs=opus',
  ]
  for (const c of candidates) {
    if (MediaRecorder.isTypeSupported(c)) return c
  }
  return ''
}

function fmtDuration(sec) {
  const s = Math.floor(sec)
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const ss = String(s % 60).padStart(2, '0')
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${ss}`
  return `${m}:${ss}`
}

function fmtBytes(bytes) {
  if (!Number.isFinite(bytes)) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

// `quick` (Quick record): no customer, transcript only. Record + Upload only (no Paste: a pasted
// text is already a transcript); every submit carries mode transcript_only; Back goes to Home (App).
// Quick opens on Record (web too: it is a short in-hand capture) and shows its "Get transcript" bar
// only once something is ready (UI-38/39). F-235: a native recording of the OTHER kind (quick vs a
// customer's consultation) is never submitted here: NativeRecord shows a line + `onOpenKind(target)`.
export default function Capture({ customer, quick = false, onBack, onSubmit, onOpenKind }) {
  const quickMode = quick ? TRANSCRIPT_ONLY : null
  // iOS chunk C: in the iPhone app with the VoiceRecorder plugin, Record is native (keeps
  // recording when locked / in the background) and is the default. Everywhere else (Safari,
  // desktop, an older app build) nothing below changes: Upload is the default mode, because
  // browser MediaRecorder can't record in the background on mobile, so long consults go
  // through the phone's own recorder → Upload here. Record stays for quick, in-hand captures.
  const [native] = useState(() => nativeRecorder.available())
  const [nativeReady, setNativeReady] = useState(null) // {id, size, durationSec, customer}
  const [unsentKey, setUnsentKey] = useState(0)
  const [mode, setMode] = useState(native || quick ? 'record' : 'upload')
  const [isRecording, setIsRecording] = useState(false)
  const [audioBlob, setAudioBlob] = useState(null)
  const [transcript, setTranscript] = useState('')
  const [recordError, setRecordError] = useState(null)
  const [elapsed, setElapsed] = useState(0)
  const [uploadedFile, setUploadedFile] = useState(null)

  const recorderRef = useRef(null)
  const chunksRef = useRef([])
  const streamRef = useRef(null)
  const timerRef = useRef(null)
  const startTsRef = useRef(0)
  const fileInputRef = useRef(null)

  // Screen Wake Lock — keeps the phone display from auto-locking while the
  // rep is actively recording. Feature-detected: browsers without the API
  // (or where the request fails) silently skip; nothing else changes.
  const wakeLockRef = useRef(null)

  async function acquireWakeLock() {
    if (typeof navigator === 'undefined' || !navigator.wakeLock) return
    if (wakeLockRef.current) return
    try {
      const lock = await navigator.wakeLock.request('screen')
      wakeLockRef.current = lock
      // The OS/browser can release the lock on its own (tab hidden, low
      // battery, etc). Clear our ref so a subsequent visibilitychange can
      // re-acquire cleanly.
      lock.addEventListener('release', () => {
        if (wakeLockRef.current === lock) wakeLockRef.current = null
      })
    } catch (_) {
      // Permissions denied or unsupported context — best-effort only.
    }
  }

  async function releaseWakeLock() {
    const lock = wakeLockRef.current
    wakeLockRef.current = null
    if (!lock) return
    try { await lock.release() } catch (_) { /* ignore */ }
  }

  useEffect(() => {
    return () => {
      if (recorderRef.current && recorderRef.current.state !== 'inactive') {
        try { recorderRef.current.stop() } catch (_) { /* ignore */ }
      }
      if (streamRef.current) {
        streamRef.current.getTracks().forEach((t) => t.stop())
      }
      if (timerRef.current) clearInterval(timerRef.current)
      releaseWakeLock()
    }
  }, [])

  // Wake Lock is auto-released the moment the tab hides. If the rep comes
  // back and recording is still going, re-acquire so the display doesn't
  // silently stop being held awake.
  useEffect(() => {
    if (typeof document === 'undefined') return
    const onVis = () => {
      if (
        document.visibilityState === 'visible' &&
        isRecording &&
        !wakeLockRef.current
      ) {
        acquireWakeLock()
      }
    }
    document.addEventListener('visibilitychange', onVis)
    return () => document.removeEventListener('visibilitychange', onVis)
  }, [isRecording])

  async function startRecording() {
    setRecordError(null)
    setAudioBlob(null)
    setElapsed(0)

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setRecordError(
        `This browser doesn't support recording. Try the ${quick ? 'Upload' : 'Paste'} tab.`,
      )
      return
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      streamRef.current = stream
      const mimeType = pickMimeType()
      const recorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream)
      recorderRef.current = recorder
      chunksRef.current = []
      recorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) chunksRef.current.push(e.data)
      }
      recorder.onstop = () => {
        const blob = new Blob(chunksRef.current, {
          type: recorder.mimeType || 'audio/webm',
        })
        setAudioBlob(blob)
        if (streamRef.current) {
          streamRef.current.getTracks().forEach((t) => t.stop())
          streamRef.current = null
        }
        if (timerRef.current) {
          clearInterval(timerRef.current)
          timerRef.current = null
        }
        releaseWakeLock()
      }
      recorder.start(250)
      setIsRecording(true)
      startTsRef.current = Date.now()
      timerRef.current = setInterval(() => {
        setElapsed((Date.now() - startTsRef.current) / 1000)
      }, 200)
      // Fire-and-forget; if the API is missing or the request fails, we
      // just don't get the wake lock — recording still works.
      acquireWakeLock()
    } catch (err) {
      const name = (err && err.name) || ''
      let msg = 'Microphone access was denied or unavailable.'
      if (name === 'NotAllowedError') {
        msg = `Microphone access was denied. You can use the ${quick ? 'Upload' : 'Paste'} tab instead.`
      } else if (name === 'NotFoundError') {
        msg = 'No microphone found on this device.'
      } else if (name === 'NotSupportedError') {
        msg = `This browser doesn't support recording. Try ${quick ? 'Upload' : 'Paste'}.`
      } else if (
        typeof location !== 'undefined' &&
        location.protocol === 'http:' &&
        location.hostname !== 'localhost' &&
        location.hostname !== '127.0.0.1'
      ) {
        msg =
          `Phones require HTTPS for the microphone. On your phone, use the ${quick ? 'Upload' : 'Paste'} tab — or run the dev server over HTTPS.`
      }
      setRecordError(msg)
      setIsRecording(false)
      releaseWakeLock()
    }
  }

  function stopRecording() {
    if (recorderRef.current && recorderRef.current.state !== 'inactive') {
      recorderRef.current.stop()
    }
    setIsRecording(false)
    // recorder.onstop also releases, but call here in case onstop fires late.
    releaseWakeLock()
  }

  function discardRecording() {
    setAudioBlob(null)
    setElapsed(0)
  }

  function openFilePicker() {
    if (fileInputRef.current) fileInputRef.current.click()
  }

  function handleFileSelected(event) {
    const file = event.target.files && event.target.files[0]
    // Clear the input so picking the same file twice still fires onChange.
    event.target.value = ''
    if (!file) return
    setUploadedFile(file)
  }

  function clearUpload() {
    setUploadedFile(null)
  }

  function submit() {
    if (native && mode === 'record') {
      if (nativeReady && sameKind(nativeReady, quickMode)) {
        // The recording's own target (a Quick record stays transcript only; see quickRecord.js).
        onSubmit({
          nativeRecording: { id: nativeReady.id, size: nativeReady.size },
          ...recordingTarget(nativeReady, customer),
        })
      }
    } else if (mode === 'record' && audioBlob) {
      onSubmit({ audioBlob, ...(quickMode ? { mode: quickMode } : {}) })
    } else if (mode === 'paste' && transcript.trim() && !quick) {
      onSubmit({ transcript: transcript.trim() })
    } else if (mode === 'upload' && uploadedFile) {
      onSubmit({ audioBlob: uploadedFile, source: '3day-app-upload', ...(quickMode ? { mode: quickMode } : {}) })
    }
  }

  const canSubmit =
    (native && mode === 'record' && !!nativeReady && sameKind(nativeReady, quickMode)) ||
    (!native && mode === 'record' && !!audioBlob && !isRecording) ||
    (mode === 'paste' && !quick && transcript.trim().length > 0) ||
    (mode === 'upload' && !!uploadedFile)

  // Tab order: native = Record, Upload, Paste; web = Upload (long consults), Record, Paste;
  // web Quick record = Record, Upload (no Paste: a pasted text is already a transcript).
  const tabs = native
    ? [{ id: 'record', label: 'Record', sub: 'Recommended' }, { id: 'upload', label: 'Upload', sub: 'Audio file' }]
    : quick
      ? [{ id: 'record', label: 'Record', sub: 'Screen on' }, { id: 'upload', label: 'Upload', sub: 'Audio file' }]
      : [{ id: 'upload', label: 'Upload', sub: 'Recommended' }, { id: 'record', label: 'Record', sub: 'Quick capture' }]
  if (!quick) tabs.push({ id: 'paste', label: 'Paste', sub: 'Transcript' })
  // Quick: the bar only once a recording / file is ready, so it never covers the record button.
  const showFooter = !quick || canSubmit

  const customerName =
    (customer && customer.display_name) ||
    (customer && `${customer.first_name || ''} ${customer.last_name || ''}`.trim()) ||
    'this customer'

  return (
    <section className="screen screen-capture">
      <header className="topbar">
        <BackButton onClick={onBack} />
        <div className="topbar-text">
          <span className="topbar-eyebrow">{quick ? 'Quick record' : 'Consultation for'}</span>
          <h2 className="topbar-title">{quick ? 'Transcript + summary' : customerName}</h2>
        </div>
      </header>

      {quick ? (
        <p className="quick-intro">
          You get the transcript and a short plain summary. Nothing is sent to FieldPulse.
        </p>
      ) : (
        <CustomerProfileCard customer={customer} />
      )}

      <div className="mode-tabs" role="tablist">
        {tabs.map((t) => (
          <button
            key={t.id}
            role="tab"
            aria-selected={mode === t.id}
            className={`mode-tab ${mode === t.id ? 'is-active' : ''}`}
            onClick={() => setMode(t.id)}
          >
            {t.label}
            <span className="mode-tab-sub">{t.sub}</span>
          </button>
        ))}
      </div>

      <div className={showFooter ? 'capture-body' : 'capture-body capture-body-end'}>
        {mode === 'upload' && (
          <div className="upload-zone">
            <input
              ref={fileInputRef}
              type="file"
              accept="audio/*,.m4a,.mp3,.wav,.aac,.ogg,.webm"
              className="upload-input"
              onChange={handleFileSelected}
            />
            {!uploadedFile && (
              <>
                {quick ? null : native ? (
                <div className="upload-lead">
                  <p className="upload-lead-body">
                    Already recorded the consult with another app, such as Voice
                    Memos? Pick the file here.
                  </p>
                </div>
                ) : (
                <div className="upload-lead">
                  <p className="upload-lead-title">
                    Best for real in-home consults
                  </p>
                  <p className="upload-lead-body">
                    Record with your phone&rsquo;s built-in <strong>Voice
                    Memos</strong> (iPhone) or <strong>Recorder</strong>{' '}
                    (Android). Those apps keep recording even if you lock the
                    phone or switch apps &mdash; the browser can&rsquo;t. When
                    the consult is done, come back here and pick the file.
                  </p>
                </div>
                )}
                <button
                  type="button"
                  className="upload-card"
                  onClick={openFilePicker}
                >
                  <span className="upload-icon" aria-hidden>
                    <Icon icon={Upload} />
                  </span>
                  <p className="upload-title">Choose an audio file</p>
                  <p className="upload-sub">Tap to pick from your phone or files app</p>
                  <p className="upload-formats">m4a · mp3 · wav · aac</p>
                </button>
              </>
            )}
            {uploadedFile && (
              <div className="record-done">
                <div className="record-done-badge" aria-hidden>
                  <Icon icon={CheckCircle2} />
                </div>
                <p className="record-done-title">{uploadedFile.name}</p>
                <p className="record-done-meta">{fmtBytes(uploadedFile.size)}</p>
                <button className="btn btn-tertiary" onClick={clearUpload}>
                  Choose a different file
                </button>
              </div>
            )}
          </div>
        )}

        {native && mode === 'record' && (
          <NativeRecordZone
            customer={customer}
            mode={quickMode}
            ready={nativeReady}
            onOpenKind={onOpenKind}
            onReadyChange={setNativeReady}
            onStopped={() => setUnsentKey((k) => k + 1)}
          />
        )}

        {!native && mode === 'record' && (
          <div className="record-zone">
            {!audioBlob && !isRecording && (
              <>
                {quick ? (
                  <p className="record-hint">
                    Keep the screen on. Locking the phone stops the recording.
                  </p>
                ) : (
                <p className="record-hint">
                  Good for a quick capture with the phone in your hand.{' '}
                  <strong>Screen must stay on</strong> &mdash; if you lock the
                  phone or switch apps, browser recording stops. For a full
                  consult, use the Upload tab.
                </p>
                )}
                <button
                  className="record-btn"
                  onClick={startRecording}
                  aria-label="Start recording"
                >
                  <Icon icon={Mic} className="record-btn-mic" />
                </button>
                <p className="record-cta">Tap to record</p>
              </>
            )}
            {isRecording && (
              <>
                <p className="record-hint">Listening…</p>
                <button
                  className="record-btn is-recording"
                  onClick={stopRecording}
                  aria-label="Stop recording"
                >
                  <span className="record-btn-square" />
                </button>
                <p className="record-timer" aria-live="polite">
                  {fmtDuration(elapsed)}
                </p>
                <p className="record-cta">Tap to stop</p>
                <p className="record-note" role="status">
                  Keep this screen open. Browser recording stops if you lock
                  the phone or switch apps.
                </p>
              </>
            )}
            {audioBlob && !isRecording && (
              <div className="record-done">
                <div className="record-done-badge" aria-hidden>
                  <Icon icon={CheckCircle2} />
                </div>
                <p className="record-done-title">Recording ready</p>
                <p className="record-done-meta">
                  {fmtDuration(elapsed)} · {fmtBytes(audioBlob.size)}
                </p>
                <button className="btn btn-tertiary" onClick={discardRecording}>
                  Re-record
                </button>
              </div>
            )}
            {recordError && <div className="record-error">{recordError}</div>}
          </div>
        )}

        {/* UI-38: below the record / upload zone, so the record button is always on screen. */}
        {native && (
          <UnsentRecordings
            excludeId={nativeReady && nativeReady.id}
            refreshKey={unsentKey}
            currentCustomer={customer}
            mode={quickMode}
            onSubmit={onSubmit}
            onOpenKind={onOpenKind}
          />
        )}

        {mode === 'paste' && !quick && (
          <div className="paste-zone">
            <label htmlFor="transcript" className="paste-label">
              Paste or type the consultation transcript
            </label>
            <textarea
              id="transcript"
              className="paste-textarea"
              placeholder="REP: ...&#10;HOMEOWNER: ..."
              value={transcript}
              onChange={(e) => setTranscript(e.target.value)}
              rows={10}
            />
            <p className="paste-hint">
              {transcript.trim().length.toLocaleString()} characters
            </p>
          </div>
        )}
      </div>

      {showFooter && (
      <div className="footer-actions footer-actions-stick">
        <button
          className="btn btn-primary btn-lg"
          disabled={!canSubmit}
          onClick={submit}
        >
          {quick ? 'Get transcript' : 'Submit Consultation'}
        </button>
        <p className="capture-async-note">
          Long recording? {quick ? 'Transcribing' : 'Processing'} continues on our servers after upload —
          you can close the app once it&rsquo;s sent.
        </p>
      </div>
      )}
    </section>
  )
}
