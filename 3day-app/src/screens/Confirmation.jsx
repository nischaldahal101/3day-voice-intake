import { useState } from 'react'
import { Copy } from 'lucide-react'
import { copyText } from '../lib/admin.js'
import { quickSummaryView, quickTitle } from '../lib/quickRecord.js'
import { Btn, PlainSummary } from './ui.jsx'

function fmtMoney(v) {
  if (v == null) return null
  const n = Number(v)
  if (!Number.isFinite(n)) return null
  return n.toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    maximumFractionDigits: 0,
  })
}

function capitalize(s) {
  if (!s || typeof s !== 'string') return s
  return s.charAt(0).toUpperCase() + s.slice(1)
}

function highlightsFor(extraction) {
  if (!extraction) return []
  const out = []

  const project = extraction.project_type
  if (project && project !== 'unknown') {
    out.push({ label: 'Project', value: capitalize(project) + ' remodel' })
  }

  const scope = extraction.scope || {}
  if (scope.project_vision) {
    out.push({ label: 'Vision', value: scope.project_vision })
  }

  const sales = extraction.sales || {}
  const lo = fmtMoney(sales.budget_low)
  const hi = fmtMoney(sales.budget_high)
  if (lo && hi) out.push({ label: 'Budget', value: `${lo}–${hi}` })
  else if (sales.budget_raw) out.push({ label: 'Budget', value: sales.budget_raw })

  if (Number.isFinite(sales.close_score_1_10)) {
    out.push({ label: 'Close score', value: `${sales.close_score_1_10} / 10` })
  }
  if (Number.isFinite(sales.likelihood_percent)) {
    out.push({ label: 'Likelihood', value: `${sales.likelihood_percent}%` })
  }

  const ra = extraction.return_appointment
  if (ra && ra.scheduled) {
    out.push({ label: 'Return visit', value: ra.details || 'Scheduled' })
  }

  return out.slice(0, 5)
}

// Plain-language label per step status (backend: fieldpulse_sync.py).
const STEP_LABEL = {
  planned: 'Would do',
  succeeded: 'Done',
  failed: 'Failed',
  sent: 'Sent, no answer',
  skipped: 'Skipped',
  held: 'Not sent (dry run)',
}

const SYNC_TITLE = {
  dry_run: 'FieldPulse: dry run',
  off: 'FieldPulse: off',
  skipped: 'FieldPulse: not linked',
  blocked: 'FieldPulse: not sent',
  succeeded: 'FieldPulse: updated',
  partial: 'FieldPulse: partly updated',
  failed: 'FieldPulse: update failed',
  pending: 'FieldPulse: pending',
}

function str(v) {
  return typeof v === 'string' && v.trim() ? v : null
}

// New jobs carry result.fieldpulse_sync; old mock-writer jobs don't (they
// render exactly as before). Every field is re-guarded: this is server JSON.
function SyncPanel({ sync }) {
  if (!sync || typeof sync !== 'object' || Array.isArray(sync)) return null
  const status = str(sync.status) || 'pending'
  const message = str(sync.message)
  const steps = Array.isArray(sync.steps)
    ? sync.steps.filter((s) => s && typeof s === 'object' && str(s.description))
    : []
  const comment = str(sync.comment_text)
  return (
    <div className={`confirm-sync sync-${status.replace(/[^a-z_]/g, '')}`}>
      <p className="confirm-sync-title">{SYNC_TITLE[status] || 'FieldPulse'}</p>
      {message && <p className="confirm-sync-msg">{message}</p>}
      {steps.length > 0 && (
        <ul className="confirm-sync-steps">
          {steps.map((s, i) => (
            <li key={`${str(s.step) || 'step'}-${i}`}>
              <span className="confirm-sync-step-status">
                {STEP_LABEL[s.status] || str(s.status) || ''}
              </span>
              <span className="confirm-sync-step-text">
                {s.description}
                {str(s.error) && s.status !== 'skipped' ? <> ({s.error})</> : null}
              </span>
            </li>
          ))}
        </ul>
      )}
      {comment && (
        <details className="confirm-transcript">
          <summary className="confirm-transcript-toggle">
            <span>
              {status === 'dry_run' ? 'Comment that would be added' : 'FieldPulse comment'}
            </span>
            <span className="confirm-transcript-count">
              {comment.length.toLocaleString()} chars
            </span>
          </summary>
          <div className="confirm-transcript-body">
            <p className="confirm-transcript-text">{comment}</p>
          </div>
        </details>
      )}
    </div>
  )
}

const CHECK = (
  <div className="confirm-badge" aria-hidden>
    <svg viewBox="0 0 24 24" width="28" height="28">
      <path d="M5 12.5l4.5 4.5L19 7" fill="none" stroke="currentColor" strokeWidth="2.5"
        strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  </div>
)

// Quick record (transcript only): the transcript itself is the result, shown open as page text (no
// nested scroll box, UI-45), Copy above it, Done sticky at the bottom. The copy result is announced
// (role=status); a failed copy says so under the button, not in it (UI-44). Nothing was sent.
// One Copy button with its announced result (role=status) and a failure line under it (UI-44).
function CopyBlock({ text, label }) {
  const [copied, setCopied] = useState(null) // 'ok' | 'failed' | null
  const copy = async () => {
    const ok = await copyText(text)
    setCopied(ok ? 'ok' : 'failed')
    setTimeout(() => setCopied(null), 2500)
  }
  return (
    <>
      <div className="confirm-quick-head">
        <Btn icon={Copy} className="btn btn-secondary confirm-copy" onClick={copy}>
          {copied === 'ok' ? 'Copied' : label}
        </Btn>
        <span className="visually-hidden" role="status">
          {copied === 'ok' ? 'Copied' : copied === 'failed' ? "Couldn't copy" : ''}
        </span>
      </div>
      {copied === 'failed' && (
        <p className="confirm-quick-error">Couldn&rsquo;t copy. Select the text by hand.</p>
      )}
    </>
  )
}

// 2026-12-30: a plain summary (result.summary) sits above the transcript with its own Copy; when it
// couldn't be made the section says so (the transcript is still the result). Jobs from before the
// summary existed show no Summary section.
function TranscriptOnlyConfirmation({ result, onDone }) {
  const transcript = typeof result.transcript === 'string' ? result.transcript : ''
  const summary = quickSummaryView(result)
  return (
    <section className="screen screen-confirmation screen-quick-done">
      <div className="confirm-card">
        {CHECK}
        {/* The record's name (AI suggestion / rename) in normal case; none = the "Quick record" eyebrow. */}
        <p className={`confirm-eyebrow${str(result.title) ? ' confirm-eyebrow-title' : ''}`}>{quickTitle(result)}</p>
        <h2 className="confirm-title">Transcript ready</h2>
        <p className="confirm-quick-note">Not sent to FieldPulse</p>
        {summary && (
          <section className="confirm-quick-section" aria-labelledby="quick-summary-title">
            <h3 id="quick-summary-title" className="confirm-quick-title">Summary</h3>
            {summary.kind === 'ok' && <CopyBlock text={summary.text} label="Copy summary" />}
            <div className="confirm-quick-body confirm-quick-summary">
              <PlainSummary view={summary} extra="An admin can try again in Consultations." />
            </div>
          </section>
        )}
        {transcript ? (
          <section className="confirm-quick-section"
            aria-labelledby={summary ? 'quick-transcript-title' : undefined}>
            {summary && <h3 id="quick-transcript-title" className="confirm-quick-title">Transcript</h3>}
            <CopyBlock text={transcript} label="Copy transcript" />
            <div className="confirm-quick-body">
              <p className="confirm-transcript-text">{transcript}</p>
            </div>
          </section>
        ) : (
          <p className="confirm-meta">No transcript came back.</p>
        )}
      </div>
      <div className="footer-actions footer-actions-stick">
        <button className="btn btn-primary btn-lg" onClick={onDone}>
          Done
        </button>
      </div>
    </section>
  )
}

export default function Confirmation({ customer, result, onDone }) {
  if (result && result.transcript_only) return <TranscriptOnlyConfirmation result={result} onDone={onDone} />

  const name =
    (customer && customer.display_name) ||
    (customer &&
      `${customer.first_name || ''} ${customer.last_name || ''}`.trim()) ||
    'the customer'

  const items = highlightsFor(result && result.extraction)
  const fpUrl = result && result.fieldpulse && result.fieldpulse.fieldpulse_url
  const elapsed = result && result.elapsed_seconds
  const matchPath = result && result.fieldpulse && result.fieldpulse.match_path
  const transcript = (result && typeof result.transcript === 'string')
    ? result.transcript
    : ''

  return (
    <section className="screen screen-confirmation">
      <div className="confirm-card">
        <div className="confirm-badge" aria-hidden>
          <svg viewBox="0 0 24 24" width="28" height="28">
            <path
              d="M5 12.5l4.5 4.5L19 7"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </div>
        <p className="confirm-eyebrow">Consultation saved</p>
        <h2 className="confirm-title">{name}</h2>
        {elapsed != null && (
          <p className="confirm-meta">
            Captured in {Math.round(elapsed)}s
            {matchPath ? <> · {matchPath.replace(/_/g, ' ')}</> : null}
          </p>
        )}
        {items.length > 0 && (
          <ul className="confirm-list">
            {items.map((it) => (
              <li key={it.label}>
                <span className="confirm-label">{it.label}</span>
                <span className="confirm-value">{it.value}</span>
              </li>
            ))}
          </ul>
        )}
        <SyncPanel sync={result && result.fieldpulse_sync} />
        {transcript && (
          <details className="confirm-transcript">
            <summary className="confirm-transcript-toggle">
              <span>Show transcript</span>
              <span className="confirm-transcript-count">
                {transcript.length.toLocaleString()} chars
              </span>
            </summary>
            <div className="confirm-transcript-body">
              <p className="confirm-transcript-text">{transcript}</p>
            </div>
          </details>
        )}
      </div>
      <div className="footer-actions">
        {fpUrl && (
          <a
            className="btn btn-secondary"
            href={fpUrl}
            target="_blank"
            rel="noreferrer"
          >
            View in FieldPulse
          </a>
        )}
        <button className="btn btn-primary btn-lg" onClick={onDone}>
          Done
        </button>
      </div>
    </section>
  )
}
