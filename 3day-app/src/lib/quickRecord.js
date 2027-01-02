// Quick record (2026-12-29): a recording or uploaded file turned into a TRANSCRIPT ONLY, with no
// customer and nothing sent to FieldPulse. Since 2026-12-30 the server adds ONE plain summary of what
// was said (result.summary, or result.summary_failure when it couldn't be made); no sales / cost
// analysis. The server side is the job's `mode`
// ("transcript_only", /consultation/submit); these are the app-side rules. Pure: no React, no network.
//
// Native recordings (iOS VoiceRecorder plugin) store an opaque "customer" snapshot next to the audio
// (customer.json). A Quick record stores QUICK_CONTEXT there instead, so a later Submit from
// "Unsent recordings" (even after an app restart) still sends transcript only. Older recordings hold a
// real customer (or nothing) and stay normal consultations. The Live Activity shows its display_name.
//
// Test: node --test src/lib/quickRecord.test.mjs

export const TRANSCRIPT_ONLY = 'transcript_only'
export const QUICK_LABEL = 'Quick record'

const QUICK_CONTEXT = Object.freeze({ mode: TRANSCRIPT_ONLY, display_name: QUICK_LABEL })

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

// The submit `mode` for a value: TRANSCRIPT_ONLY or null (anything else = a normal consultation).
export function submitMode(mode) {
  return mode === TRANSCRIPT_ONLY ? TRANSCRIPT_ONLY : null
}

// What the native recorder stores with a new recording.
export function recordingContext(customer, mode) {
  if (submitMode(mode)) return { ...QUICK_CONTEXT }
  return isObj(customer) ? customer : null
}

// A stored snapshot back to {customer, mode}.
export function readRecordingContext(stored) {
  if (isObj(stored) && stored.mode === TRANSCRIPT_ONLY) return { customer: null, mode: TRANSCRIPT_ONLY }
  return { customer: isObj(stored) ? stored : null, mode: null }
}

// Who a submit of a stored recording is for: a Quick record never takes the screen's customer;
// a normal recording without its own customer falls back to the screen's (as before).
export function recordingTarget(rec, screenCustomer) {
  if (isObj(rec) && rec.mode === TRANSCRIPT_ONLY) return { customer: null, mode: TRANSCRIPT_ONLY }
  return { customer: (isObj(rec) && isObj(rec.customer) ? rec.customer : null) || screenCustomer || null }
}

// Plain name for a recording / screen target: the customer's name, "Quick record", or null.
export function targetName(customer, mode) {
  if (submitMode(mode)) return QUICK_LABEL
  if (!isObj(customer)) return null
  const name = typeof customer.display_name === 'string' ? customer.display_name.trim() : ''
  if (name) return name
  return `${customer.first_name || ''} ${customer.last_name || ''}`.trim() || null
}

// A /job-status answer (or its shaped result) is a Quick record job.
export function isTranscriptOnly(data) {
  if (!isObj(data)) return false
  return data.transcript_only === true || (isObj(data.result) && data.result.transcript_only === true)
}

// F-235 / UI-37: each capture screen only submits recordings of its OWN kind (Quick record screen:
// quick recordings; a customer's screen: normal ones), so the screen's promise ("transcript only" /
// "Submit Consultation") always matches what is sent. `screenMode` = the screen's submit mode.
export function sameKind(rec, screenMode) {
  return submitMode(isObj(rec) ? rec.mode : null) === submitMode(screenMode)
}

// Unsent recordings split for a screen: `mine` are offered there, `others` only counted.
export function splitUnsent(list, screenMode) {
  const mine = []
  const others = []
  for (const rec of Array.isArray(list) ? list : []) (sameKind(rec, screenMode) ? mine : others).push(rec)
  return { mine, others }
}

// One muted line about the other kind's unsent recordings (null when there are none).
// {text, action} = the line and the label of the link to the right screen.
export function otherUnsentNote(count, screenMode) {
  const n = Number(count) || 0
  if (n <= 0) return null
  if (submitMode(screenMode)) {
    return {
      text: n === 1 ? '1 consultation is also unsent. Open New Consultation to send it.'
        : `${n} consultations are also unsent. Open New Consultation to send them.`,
      action: 'Open New Consultation',
    }
  }
  return {
    text: n === 1 ? '1 quick record is also unsent. Open Quick record to get its transcript.'
      : `${n} quick records are also unsent. Open Quick record to get their transcripts.`,
    action: 'Open Quick record',
  }
}

// A live / ready recording of the other kind on this screen: what to say instead of a Submit.
// {text, action, target} (target = {mode} or {customer} for App's switch), or null when it is this
// screen's kind.
export function otherKindNote(rec, screenMode) {
  if (!isObj(rec) || sameKind(rec, screenMode)) return null
  if (submitMode(rec.mode)) {
    return {
      text: 'This is a Quick record (transcript only). Send it from the Quick record screen.',
      action: 'Open Quick record',
      target: { customer: null, mode: TRANSCRIPT_ONLY },
    }
  }
  const customer = isObj(rec.customer) ? rec.customer : null
  const name = targetName(customer, null)
  return {
    text: name ? `This recording is a consultation for ${name}, not a quick record.`
      : 'This recording is a consultation, not a quick record.',
    action: name ? `Open consultation for ${name}` : 'Open New Consultation',
    target: { customer, mode: null },
  }
}

// UI-40: a failed Quick record's error in plain words (the server's text otherwise).
export const NO_SPEECH_TEXT = 'No speech was found in this recording. Try again closer to the speaker.'
export function quickFailureText(message) {
  const m = typeof message === 'string' ? message : ''
  if (/empty transcript/i.test(m)) return NO_SPEECH_TEXT
  return m || "The recording couldn't be turned into text."
}

// A Quick record's name: its title (the AI's suggestion or a user's rename, /job-status, admin list
// and detail `title`), else "Quick record".
export const TITLE_MAX = 80
export function quickTitle(data) {
  const t = isObj(data) && typeof data.title === 'string' ? data.title.trim() : ''
  return t || QUICK_LABEL
}

// Rename (AdminDetail): the typed name checked like the server does (admin_panel.clean_title:
// tabs / line breaks -> space, every other control / format character dropped except the emoji
// joiner, spaces collapsed, 1..TITLE_MAX). AI-3: a name with nothing visible (only joiners, filler
// letters, marks) is "Type a name."; the length counts code points like the server (an emoji = 1).
// {title} or {error}. The server checks again.
const INVISIBLE = /(?!\u200d)\p{C}/gu
const VISIBLE = /[^\p{Z}\p{C}\p{M}\s\u115f\u1160\u3164\uffa0\u2800\u180e]/u
export function checkTitle(value) {
  const t = String(value == null ? '' : value)
    .replace(/[\t\n\r\v\f\u2028\u2029]/g, ' ')
    .replace(INVISIBLE, '')
    .replace(/\s+/g, ' ').trim()
  if (!VISIBLE.test(t)) return { error: 'Type a name.' }
  if ([...t].length > TITLE_MAX) return { error: `Keep the name to ${TITLE_MAX} characters or fewer.` }
  return { title: t }
}
// The list's Rename dialog (UI-67): what Save does with the typed text. `current` = the row's title
// (null / '' = no name yet, shown as "Quick record"). {same: true} = close without a request (the
// cleaned name equals the current one, or the field was left empty on a record with no name);
// {error} = say it under the field; {title} = send it.
export function planRename(current, typed) {
  const now = typeof current === 'string' ? current.trim() : ''
  const raw = String(typed == null ? '' : typed)
  if (!now && !raw.trim()) return { same: true }
  const checked = checkTitle(raw)
  if (checked.error) return checked
  if (checked.title === now) return { same: true }
  return { title: checked.title }
}
// "Rename quick record: <name>, <date>" for the list's swipe action (VoiceOver reads it).
export function renameActionLabel(row, when) {
  return `Rename quick record: ${quickTitle(row)}, ${when || 'unknown date'}`
}
// A failed rename in plain words (UI-62). The server's own sentence (without "Rename failed (HTTP n): ")
// only where it is written for people: 400 / 409, and the app's own 401 / 403 / 429 notes. 404 = the
// record is gone. Anything else (no connection, a server error) = one fixed sentence.
export const RENAME_FAILED_TEXT = 'Couldn\u2019t rename it. Check your connection and try again.'
export function renameErrorText(e) {
  const status = e && Number(e.status)
  const m = ((e && e.message) || '').replace(/^Rename failed \(HTTP \d+\):\s*/, '')
  if (status === 404) return 'This quick record no longer exists.'
  if ([400, 401, 403, 409, 429].includes(status) && m && !/^Rename failed/.test(m)) return m
  return RENAME_FAILED_TEXT
}

// Plain summary (2026-12-30) of a Quick record: `data` = a job result or the admin detail (both
// carry `summary` text or `summary_failure` {message, at}). Returns null when neither is there (a
// job from before the summary existed: show nothing), {kind: 'failed', text} when it couldn't be
// made, else {kind: 'ok', text, sections, paragraphs, bullets}. Lines starting "- " / "* " / "• " are
// bullets (marker removed), other non-empty lines are paragraphs, in order. Long recordings come with
// section headings ("Key points:", "Decisions:", "Next steps:", or a markdown "## ..." line): each
// starts a new entry in `sections` [{heading: string|null, paragraphs, bullets}] (the first one has
// heading null: the opening paragraph). `paragraphs` / `bullets` = all of them, flat. `text` = what
// Copy copies. UI-56: the server's fixed "too little was said" sentence (extractor.SUMMARY_TOO_SHORT,
// kept equal by test_extraction_failures) is {kind: 'note', text}: shown as plain text, nothing worth
// copying.
export const SUMMARY_FAILED_TEXT = 'Summary couldn\u2019t be made.'
export const SUMMARY_TOO_SHORT_TEXT = 'Too little was said in this recording to make a summary.'
const KNOWN_HEADINGS = { 'key points': 'Key points', decisions: 'Decisions', 'next steps': 'Next steps' }
function headingOf(line) {
  const plain = line.replace(/^#{1,4}\s*/, '').replace(/^\*\*(.*)\*\*$/, '$1').trim()
  const bare = plain.replace(/\s*:\s*$/, '').replace(/^\*\*(.*)\*\*$/, '$1').trim()
  const known = KNOWN_HEADINGS[bare.toLowerCase()]
  if (known) return known
  if (/^#{1,4}\s+\S/.test(line) && bare) return bare
  return null
}
export function quickSummaryView(data) {
  if (!isObj(data)) return null
  const raw = typeof data.summary === 'string' ? data.summary.trim() : ''
  if (raw === SUMMARY_TOO_SHORT_TEXT) return { kind: 'note', text: raw }
  if (raw) {
    const sections = [{ heading: null, paragraphs: [], bullets: [] }]
    const paragraphs = []
    const bullets = []
    for (const line of raw.split(/\r?\n/)) {
      const t = line.trim()
      if (!t) continue
      const heading = headingOf(t)
      if (heading) { sections.push({ heading, paragraphs: [], bullets: [] }); continue }
      const cur = sections[sections.length - 1]
      const m = /^[-*\u2022](?:\s+(.*))?$/.exec(t)
      if (m) {
        if (m[1] && m[1].trim()) { cur.bullets.push(m[1].trim()); bullets.push(m[1].trim()) }
      } else { cur.paragraphs.push(t); paragraphs.push(t) }
    }
    // A heading with nothing under it is dropped (the server is told to leave such sections out).
    const kept = sections.filter((x) => x.paragraphs.length || x.bullets.length)
    return { kind: 'ok', text: raw, sections: kept, paragraphs, bullets }
  }
  if (isObj(data.summary_failure)) return { kind: 'failed', text: SUMMARY_FAILED_TEXT }
  return null
}
