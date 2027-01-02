// node --test src/lib/quickRecord.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  QUICK_LABEL, TRANSCRIPT_ONLY, isTranscriptOnly, readRecordingContext, recordingContext,
  recordingTarget, submitMode, targetName, sameKind, splitUnsent, otherUnsentNote, otherKindNote,
} from './quickRecord.js'
import { createNativeRecorder } from './nativeRecorder.js'

const ann = { id: 42, display_name: 'Ann Lee' }

test('submitMode: only the exact value is transcript only', () => {
  assert.equal(submitMode(TRANSCRIPT_ONLY), TRANSCRIPT_ONLY)
  for (const v of [undefined, null, '', 'TRANSCRIPT_ONLY', 'normal', 1, {}]) assert.equal(submitMode(v), null)
})

test('recordingContext / readRecordingContext round trip', () => {
  const quick = recordingContext(ann, TRANSCRIPT_ONLY)          // the customer is ignored
  assert.deepEqual(quick, { mode: TRANSCRIPT_ONLY, display_name: QUICK_LABEL })
  assert.deepEqual(readRecordingContext(quick), { customer: null, mode: TRANSCRIPT_ONLY })
  assert.equal(recordingContext(ann, null), ann)
  assert.equal(recordingContext(null, undefined), null)
  assert.deepEqual(readRecordingContext(ann), { customer: ann, mode: null })
  // Older recordings: a customer, nothing, or junk = a normal consultation.
  assert.deepEqual(readRecordingContext(null), { customer: null, mode: null })
  assert.deepEqual(readRecordingContext('x'), { customer: null, mode: null })
  assert.deepEqual(readRecordingContext({ mode: 'other', display_name: 'B' }).mode, null)
})

test('recordingTarget: a Quick record never takes the screen customer', () => {
  assert.deepEqual(recordingTarget({ id: 'r', mode: TRANSCRIPT_ONLY, customer: null }, ann),
    { customer: null, mode: TRANSCRIPT_ONLY })
  assert.deepEqual(recordingTarget({ id: 'r', customer: { id: 7 } }, ann), { customer: { id: 7 } })
  assert.deepEqual(recordingTarget({ id: 'r', customer: null }, ann), { customer: ann })
  assert.deepEqual(recordingTarget({ id: 'r' }, null), { customer: null })
  assert.equal('mode' in recordingTarget({ id: 'r' }, ann), false)   // normal payload unchanged
})

test('targetName and isTranscriptOnly', () => {
  assert.equal(targetName(null, TRANSCRIPT_ONLY), QUICK_LABEL)
  assert.equal(targetName(ann, null), 'Ann Lee')
  assert.equal(targetName({ first_name: 'Bo', last_name: 'Ray' }), 'Bo Ray')
  assert.equal(targetName(null, null), null)
  assert.equal(isTranscriptOnly({ transcript_only: true }), true)
  assert.equal(isTranscriptOnly({ result: { transcript_only: true } }), true)
  assert.equal(isTranscriptOnly({ transcript_only: 'yes' }), false)
  assert.equal(isTranscriptOnly(null), false)
})

// --- nativeRecorder carries the mode through the phone's stored recordings -----------------

function plugin(stored) {
  const calls = []
  return {
    calls,
    async start(opts) { calls.push(['start', opts]); return { id: 'rec-1' } },
    async status() { return { state: 'recording', id: 'rec-1', elapsedSec: 3, customer: stored } },
    async pending() { return { recordings: [{ id: 'rec-1', customer: stored }, { id: 'rec-2', customer: ann }] } },
    async upload() {},
    async markSubmitted() {},
    async discard() {},
    async addListener() { return { remove: async () => {} } },
  }
}
const env = (p) => ({ isNative: () => true, hasPlugin: () => true, getPlugin: () => p, sleep: async () => {} })

test('nativeRecorder: start stores the quick context; pending/status read it back', async () => {
  const stored = recordingContext(null, TRANSCRIPT_ONLY)
  const p = plugin(stored)
  const r = createNativeRecorder(env(p))
  await r.start(ann, TRANSCRIPT_ONLY)
  assert.deepEqual(p.calls[0], ['start', { customer: stored }])
  await r.start(ann)
  assert.deepEqual(p.calls[1], ['start', { customer: ann }])
  const [quick, normal] = await r.pending()
  assert.deepEqual(quick, { id: 'rec-1', customer: null, mode: TRANSCRIPT_ONLY })
  assert.deepEqual(normal, { id: 'rec-2', customer: ann })           // older shape untouched
  const s = await r.status()
  assert.equal(s.mode, TRANSCRIPT_ONLY)
  assert.equal(s.customer, null)
})

test('nativeRecorder.sendRecording: transcript only submits the mode and no customer', async () => {
  const r = createNativeRecorder(env(plugin(null)))
  const sent = []
  const api = {
    requestUploadUrl: async (o) => { sent.push(['presign', o]); return { upload_url: 'https://r2/u', audio_key: 'consultations/k.m4a' } },
    submitConsultationJob: async (o) => { sent.push(['submit', o]); return { job_id: 'job-1', status: 'queued' } },
  }
  await r.sendRecording({ id: 'rec-1', size: 10, customer: ann, mode: TRANSCRIPT_ONLY, api })
  assert.equal(sent[0][1].customerId ?? null, null)          // no customer on the presign either
  assert.deepEqual(sent[1][1], { audioKey: 'consultations/k.m4a', customer: null, source: '3day-app-record',
    mode: TRANSCRIPT_ONLY })
  sent.length = 0
  await r.sendRecording({ id: 'rec-3', size: 10, customer: ann, api })
  assert.deepEqual(sent[1][1], { audioKey: 'consultations/k.m4a', customer: ann, source: '3day-app-record' })
})

test('sameKind / splitUnsent: each screen offers only its own kind (F-235, UI-37)', () => {
  const q = { id: 'q', mode: TRANSCRIPT_ONLY, customer: null }
  const a = { id: 'a', customer: ann }
  const bare = { id: 'b' }
  assert.equal(sameKind(q, TRANSCRIPT_ONLY), true)
  assert.equal(sameKind(q, null), false)
  assert.equal(sameKind(a, TRANSCRIPT_ONLY), false)
  assert.equal(sameKind(a, null), true)
  assert.equal(sameKind(bare, null), true)
  assert.equal(sameKind(null, null), true)
  const quickSide = splitUnsent([q, a, bare], TRANSCRIPT_ONLY)
  assert.deepEqual(quickSide.mine.map((r) => r.id), ['q'])
  assert.deepEqual(quickSide.others.map((r) => r.id), ['a', 'b'])
  const normalSide = splitUnsent([q, a, bare], null)
  assert.deepEqual(normalSide.mine.map((r) => r.id), ['a', 'b'])
  assert.deepEqual(normalSide.others.map((r) => r.id), ['q'])
  assert.deepEqual(splitUnsent(null, null), { mine: [], others: [] })
})

test('otherUnsentNote: one muted line pointing to the right screen', () => {
  assert.equal(otherUnsentNote(0, TRANSCRIPT_ONLY), null)
  assert.match(otherUnsentNote(1, TRANSCRIPT_ONLY).text, /^1 consultation is also unsent\. Open New Consultation/)
  assert.match(otherUnsentNote(2, TRANSCRIPT_ONLY).text, /^2 consultations are also unsent/)
  assert.equal(otherUnsentNote(1, TRANSCRIPT_ONLY).action, 'Open New Consultation')
  assert.match(otherUnsentNote(1, null).text, /^1 quick record is also unsent/)
  assert.equal(otherUnsentNote(3, null).action, 'Open Quick record')
})

test('otherKindNote: a ready recording of the other kind gets a line + switch target', () => {
  const q = { id: 'q', mode: TRANSCRIPT_ONLY, customer: null }
  const a = { id: 'a', customer: ann, mode: null }
  assert.equal(otherKindNote(q, TRANSCRIPT_ONLY), null)
  assert.equal(otherKindNote(a, null), null)
  assert.equal(otherKindNote(null, null), null)
  const onNormal = otherKindNote(q, null)
  assert.deepEqual(onNormal.target, { customer: null, mode: TRANSCRIPT_ONLY })
  assert.equal(onNormal.action, 'Open Quick record')
  const onQuick = otherKindNote(a, TRANSCRIPT_ONLY)
  assert.deepEqual(onQuick.target, { customer: ann, mode: null })
  assert.match(onQuick.text, /consultation for Ann Lee/)
  assert.equal(onQuick.action, 'Open consultation for Ann Lee')
  const noName = otherKindNote({ id: 'x' }, TRANSCRIPT_ONLY)
  assert.deepEqual(noName.target, { customer: null, mode: null })
  assert.equal(noName.action, 'Open New Consultation')
})

test('quickFailureText: empty transcript in plain words (UI-40)', async () => {
  const { quickFailureText, NO_SPEECH_TEXT } = await import('./quickRecord.js')
  assert.equal(quickFailureText('Transcription returned an empty transcript'), NO_SPEECH_TEXT)
  assert.equal(quickFailureText('Deepgram timed out'), 'Deepgram timed out')
  assert.match(quickFailureText(null), /couldn't be turned into text/)
})

test('quickSummaryView: plain summary split into paragraphs + bullets', async () => {
  const { quickSummaryView } = await import('./quickRecord.js')
  const v = quickSummaryView({ summary: '  They talked about the deck.\nStain was agreed.\n\n- Call Friday\n* Send photos\n• Order stain\n-   \n' })
  assert.equal(v.kind, 'ok')
  assert.deepEqual(v.paragraphs, ['They talked about the deck.', 'Stain was agreed.'])
  assert.deepEqual(v.bullets, ['Call Friday', 'Send photos', 'Order stain'])
  assert.match(v.text, /^They talked/)
  // A dash inside a sentence is not a bullet.
  assert.deepEqual(quickSummaryView({ summary: 'A - B' }).bullets, [])
  assert.deepEqual(quickSummaryView({ summary: 'A\r\n- b' }).bullets, ['b'])
})

test('quickSummaryView: failure, nothing, and a summary wins over a stale failure', async () => {
  const { quickSummaryView, SUMMARY_FAILED_TEXT } = await import('./quickRecord.js')
  assert.deepEqual(quickSummaryView({ summary_failure: { message: 'x', at: 't' } }),
    { kind: 'failed', text: SUMMARY_FAILED_TEXT })
  assert.equal(SUMMARY_FAILED_TEXT, 'Summary couldn\u2019t be made.')
  assert.equal(quickSummaryView({ summary: '   ', summary_failure: { message: 'x' } }).kind, 'failed')
  assert.equal(quickSummaryView({ summary: 'ok', summary_failure: { message: 'x' } }).kind, 'ok')
  assert.equal(quickSummaryView({ transcript: 'old job' }), null)
  assert.equal(quickSummaryView({ summary_failure: 'x' }), null)
  assert.equal(quickSummaryView(null), null)
  assert.equal(quickSummaryView([]), null)
})

test('quickSummaryView: the fixed too-little-said sentence is a note (no Copy), anything else is ok', async () => {
  const { quickSummaryView, SUMMARY_TOO_SHORT_TEXT } = await import('./quickRecord.js')
  assert.deepEqual(quickSummaryView({ summary: `  ${SUMMARY_TOO_SHORT_TEXT}\n` }),
    { kind: 'note', text: SUMMARY_TOO_SHORT_TEXT })
  assert.equal(quickSummaryView({ summary: `${SUMMARY_TOO_SHORT_TEXT} Call Friday.` }).kind, 'ok')
  assert.equal(quickSummaryView({ summary: SUMMARY_TOO_SHORT_TEXT, summary_failure: { message: 'x' } }).kind, 'note')
})

test('quickSummaryView: long summaries split into sections by their headings', async () => {
  const { quickSummaryView } = await import('./quickRecord.js')
  const v = quickSummaryView({
    summary: 'They went over the whole job.\n\nKey points:\n- Deck is 12 by 16\n- Stain grey\n\n' +
      '**Decisions:**\n- Grey stain\n\n## Next steps\n- Photos Friday\n\nDecisions:\n\n',
  })
  assert.equal(v.kind, 'ok')
  assert.deepEqual(v.sections, [
    { heading: null, paragraphs: ['They went over the whole job.'], bullets: [] },
    { heading: 'Key points', paragraphs: [], bullets: ['Deck is 12 by 16', 'Stain grey'] },
    { heading: 'Decisions', paragraphs: [], bullets: ['Grey stain'] },
    { heading: 'Next steps', paragraphs: [], bullets: ['Photos Friday'] },
  ]) // the trailing empty "Decisions:" is dropped
  assert.deepEqual(v.bullets, ['Deck is 12 by 16', 'Stain grey', 'Grey stain', 'Photos Friday'])
  // Short summaries: one section without a heading; a sentence ending in ":" is not a heading.
  const s = quickSummaryView({ summary: 'They agreed on this:\n- Call Friday' })
  assert.deepEqual(s.sections, [{ heading: null, paragraphs: ['They agreed on this:'], bullets: ['Call Friday'] }])
  assert.deepEqual(quickSummaryView({ summary: '- Decisions\n- Key points:' }).sections[0].bullets,
    ['Decisions', 'Key points:'])
})

test('quickTitle: the title, else "Quick record"', async () => {
  const { quickTitle, QUICK_LABEL } = await import('./quickRecord.js')
  assert.equal(quickTitle({ title: '  Deck plans ' }), 'Deck plans')
  for (const d of [{ title: '' }, { title: '   ' }, { title: null }, { title: 3 }, {}, null]) {
    assert.equal(quickTitle(d), QUICK_LABEL)
  }
})

test('checkTitle / renameErrorText: the rename rules', async () => {
  const { checkTitle, renameErrorText, TITLE_MAX } = await import('./quickRecord.js')
  assert.deepEqual(checkTitle('  Deck\tplans\u0007 \u202e\n'), { title: 'Deck plans' })
  assert.deepEqual(checkTitle('   '), { error: 'Type a name.' })
  assert.deepEqual(checkTitle(null), { error: 'Type a name.' })
  assert.equal(checkTitle('x'.repeat(TITLE_MAX)).title.length, TITLE_MAX)
  assert.match(checkTitle('x'.repeat(TITLE_MAX + 1)).error, /80 characters/)
  const err = (message, status) => Object.assign(new Error(message), status ? { status } : {})
  assert.equal(renameErrorText(err('Rename failed (HTTP 409): Only a quick record can be renamed.', 409)),
    'Only a quick record can be renamed.')
  assert.equal(renameErrorText(err('Too many requests. Wait a minute and try again.', 429)),
    'Too many requests. Wait a minute and try again.')
  assert.equal(renameErrorText(err('Rename failed (HTTP 400): Type a name.', 400)), 'Type a name.')
  // UI-62: no connection / server errors / a 400 without a sentence = one friendly text
  for (const e of [null, err('Load failed'), err('Failed to fetch'), err('Rename failed (HTTP 500): Internal server error', 500),
    err('Rename failed (HTTP 502)', 502), err('Rename failed (HTTP 400)', 400)]) {
    assert.equal(renameErrorText(e), 'Couldn\u2019t rename it. Check your connection and try again.')
  }
  assert.equal(renameErrorText(err('Rename failed (HTTP 404): Consultation not found: job_x', 404)),
    'This quick record no longer exists.')
})

test('AI-3: checkTitle refuses blank-looking names and counts code points like the server', async () => {
  const { checkTitle, TITLE_MAX } = await import('./quickRecord.js')
  for (const raw of ['\u200d', '\u3164', ' \u200d\u3164 ', '\u115f\u1160', '\uffa0', '\u2800\u2800',
    '\ufe0f', '\u0301\u200b', '\u180e']) {
    assert.deepEqual(checkTitle(raw), { error: 'Type a name.' }, JSON.stringify(raw))
  }
  assert.deepEqual(checkTitle('\u3164Deck'), { title: '\u3164Deck' })
  assert.deepEqual(checkTitle('Family \u{1F468}\u200d\u{1F469} call'), { title: 'Family \u{1F468}\u200d\u{1F469} call' })
  assert.ok(checkTitle('\u{1F600}'.repeat(TITLE_MAX)).title)              // 80 emoji = 80 (160 UTF-16 units)
  assert.match(checkTitle('\u{1F600}'.repeat(TITLE_MAX + 1)).error, /80 characters/)
})

test('planRename (UI-67 list dialog): unchanged closes, errors stay, a new name is sent cleaned', async () => {
  const { planRename, renameActionLabel } = await import('./quickRecord.js')
  assert.deepEqual(planRename('Kitchen call', 'Kitchen call'), { same: true })
  assert.deepEqual(planRename('Kitchen call', '  Kitchen   call '), { same: true })
  assert.deepEqual(planRename(null, ''), { same: true })       // no name, field left empty
  assert.deepEqual(planRename('', '   '), { same: true })
  assert.deepEqual(planRename(null, 'Quick record'), { title: 'Quick record' }) // typed explicitly = a real name
  assert.deepEqual(planRename('Kitchen call', ''), { error: 'Type a name.' })
  assert.deepEqual(planRename('Kitchen call', '\u200d'), { error: 'Type a name.' })
  assert.match(planRename('a', 'x'.repeat(81)).error, /80 characters/)
  assert.deepEqual(planRename('Kitchen call', ' Henderson\tkitchen walk '), { title: 'Henderson kitchen walk' })
  assert.deepEqual(planRename(undefined, 'Deck'), { title: 'Deck' })
  assert.equal(renameActionLabel({ title: 'Deck' }, 'Dec 31, 9:04 AM'), 'Rename quick record: Deck, Dec 31, 9:04 AM')
  assert.equal(renameActionLabel({ title: null }, null), 'Rename quick record: Quick record, unknown date')
})
