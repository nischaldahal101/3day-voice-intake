// iOS chunk C: the ONLY module that touches the native "VoiceRecorder" Capacitor plugin
// (3day-app/ios/App/App/VoiceRecorderPlugin.swift).
//
// available() is false in Safari / desktop AND in an installed app build that doesn't have the
// plugin yet (web deploys reach old app builds at once): then nothing here is called and the app
// behaves exactly as before (browser MediaRecorder, Upload, Paste).
//
// Native recordings live on the phone until discard(); sendRecording() discards ONLY after the
// consultation job was created, so a failed upload / submit never loses audio.
//
// Test: node --test src/lib/nativeRecorder.test.mjs (fake plugin, no Capacitor).
import { Capacitor, registerPlugin } from '@capacitor/core'
import { readRecordingContext, recordingContext, submitMode } from './quickRecord.js'

export const PLUGIN_NAME = 'VoiceRecorder'
export const CONTENT_TYPE = 'audio/mp4'           // AAC .m4a, on orchestrator.AUDIO_CONTENT_TYPES
export const UPLOAD_ATTEMPTS = 3
export const RETRY_DELAYS_MS = [2000, 5000]       // before attempt 2, before attempt 3

// Plugin rejections that another attempt can't fix.
const PERMANENT_CODES = new Set(['NOT_FOUND', 'EMPTY', 'BAD_ARGS', 'ACTIVE', 'STITCH_FAILED', 'SUBMITTED'])

export const UPLOAD_FAILED_NOTE = 'The recording is still saved on this phone. Press Try again.'

const sleepMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// A request to our server that failed with 4xx (except 408) won't succeed on a retry
// (413 too big, 401 signed out, 403 no access, 429 rate limited: wait, don't hammer).
function permanent(err) {
  if (err && PERMANENT_CODES.has(err.code)) return true
  const s = err && err.status
  return Number.isInteger(s) && s >= 400 && s < 500 && s !== 408
}

// Plain-words message for a failed native call (codes = RecorderError.code in Swift).
export function recorderErrorMessage(err) {
  const code = err && err.code
  switch (code) {
    case 'MIC_DENIED':
      return 'Microphone access is off for VoiceConsult. Turn it on in Settings → VoiceConsult → Microphone, or use Upload.'
    case 'BUSY': return 'A recording is already in progress.'
    case 'NOT_RECORDING': return 'The recording is not running.'
    case 'RESUME_FAILED': return "The recording couldn't resume yet. Close the other app or end the call, then tap Resume."
    case 'START_FAILED': return "The recording couldn't start. Try again, or use Upload."
    case 'STITCH_FAILED': return "The recording couldn't be saved as one file. It is still on this phone; try Submit again."
    case 'NOT_FOUND': return 'That recording is no longer on this phone.'
    case 'EMPTY': return 'That recording has no audio.'
    case 'SUBMITTED': return 'This recording was already sent. Check Consultations.'
    case 'UPLOAD_HTTP': case 'UPLOAD_NETWORK': case 'UPLOAD_CANCELLED':
      return `Couldn't upload the recording. ${UPLOAD_FAILED_NOTE}`
    default:
      return (err && err.message) || 'Something went wrong with the recording.'
  }
}

// States in which a recording is live.
export const LIVE_STATES = new Set(['recording', 'paused', 'interrupted', 'stopping'])

// C2: the recording id to show as "Recording ready" when a status() poll sees it was stopped
// OUTSIDE the app's Stop button (4 h limit, Live Activity Stop, also while the page was frozen):
// the previous poll saw a live state and now it is idle with autoStoppedId. Otherwise null (a stop
// this screen never saw live still shows up in "Unsent recordings" via pending()).
export function stoppedOutside(prevState, status) {
  if (!status || status.state !== 'idle' || !status.autoStoppedId) return null
  return LIVE_STATES.has(prevState) ? status.autoStoppedId : null
}

// env = { isNative(): bool, hasPlugin(): bool, getPlugin(): plugin, sleep?(ms) }. The default
// env is Capacitor; tests pass a fake.
export function createNativeRecorder(env) {
  const sleep = env.sleep || sleepMs
  let plugin = null
  const p = () => plugin || (plugin = env.getPlugin())

  function available() {
    try { return !!(env.isNative() && env.hasPlugin()) } catch (_) { return false }
  }

  // Quick record: `mode` transcript_only stores quickRecord's context instead of the customer, and
  // pending() / status() read it back as {customer: null, mode} (other recordings: unchanged shape).
  const start = (customer, mode) => p().start({ customer: recordingContext(customer, mode) })   // -> {id}
  const stop = () => p().stop()                                           // -> {id, durationSec, size}
  const pause = () => p().pause()        // C2: user pause; status "paused", never auto-resumed
  const resume = () => p().resume()      // from "interrupted" or "paused"
  // -> {state idle|recording|paused|interrupted|stopping, id, elapsedSec, customer?, autoStoppedId?}
  // autoStoppedId: the last recording stopped OUTSIDE the app's Stop button (4 h limit, Live Activity Stop).
  const withMode = (rec) => {
    if (!rec || typeof rec !== 'object') return rec
    const ctx = readRecordingContext(rec.customer)
    return ctx.mode ? { ...rec, ...ctx } : rec
  }
  const status = async () => withMode(await p().status())
  const pending = async () => {
    const res = await p().pending()
    return (res && Array.isArray(res.recordings)) ? res.recordings.map(withMode) : []
  }
  const discard = (id) => p().discard({ id })
  const markSubmitted = (id, jobId) => p().markSubmitted({ id, jobId: jobId ? String(jobId) : '' })

  // PUT the recording with up to 3 attempts, a FRESH presigned URL each time (they last 15 min).
  // getUrl(attempt) -> {url, contentType}. Never discards. Rejects with the last error.
  // Progress is best effort: the listener is registered without waiting for it (Capacitor's
  // addListener promise never settles if registration fails), so it can never block an upload.
  async function uploadRecording(id, getUrl, onProgress) {
    let listening = null
    try {
      if (onProgress) {
        try {
          listening = Promise.resolve(p().addListener('uploadProgress', (ev) => {
            if (ev && ev.id === id && Number.isFinite(ev.fraction)) onProgress(ev.fraction)
          })).catch(() => null)
        } catch (_) { listening = null }
      }
      let lastErr = null
      for (let attempt = 1; attempt <= UPLOAD_ATTEMPTS; attempt += 1) {
        if (attempt > 1) await sleep(RETRY_DELAYS_MS[attempt - 2] || 0)
        try {
          const { url, contentType } = await getUrl(attempt)
          await p().upload({ id, url, contentType })
          return
        } catch (err) {
          lastErr = err
          if (permanent(err)) break
        }
      }
      throw lastErr
    } finally {
      if (listening) {
        listening.then((h) => (h && h.remove ? h.remove() : null)).catch(() => { /* ignore */ })
      }
    }
  }

  // The whole native submit: presign (audio/mp4, "<id>.m4a", size) -> uploadRecording ->
  // submitConsultationJob -> markSubmitted -> discard. api = { requestUploadUrl, submitConsultationJob }.
  // markSubmitted + discard run ONLY after the job exists; their failures are swallowed (the job
  // is what counts). F-185: a recording marked submitted is never offered as unsent again and
  // its upload is refused (SUBMITTED); the next pending() deletes it if discard didn't.
  // A Retry after "uploaded but the submit failed" skips the upload: the R2 key of a finished
  // upload is kept for this page load (memory only) and dropped once the job exists or the server
  // refused / deleted the object (submit 400 / 404 / 413: storage.check_upload deletes rejects).
  const uploadedKeys = new Map()

  // `mode` transcript_only (Quick record): submitted with that mode and never with a customer.
  async function sendRecording({ id, size, customer: forCustomer, mode, source, api, onProgress, onUploaded }) {
    const quick = submitMode(mode)
    const customer = quick ? null : forCustomer
    let audioKey = uploadedKeys.get(id) || null
    if (!audioKey) {
      await uploadRecording(id, async () => {
        const up = await api.requestUploadUrl({
          filename: `${id}.m4a`,
          contentType: CONTENT_TYPE,
          customerId: customer && customer.id,
          size: Number.isInteger(size) && size > 0 ? size : undefined,
        })
        audioKey = up.audio_key
        return { url: up.upload_url, contentType: CONTENT_TYPE }
      }, onProgress)
      uploadedKeys.set(id, audioKey)
    }
    if (onUploaded) onUploaded()
    let submitted
    try {
      submitted = await api.submitConsultationJob({
        audioKey, customer, source: source || '3day-app-record', ...(quick ? { mode: quick } : {}),
      })
    } catch (err) {
      if (err && [400, 404, 413].includes(err.status)) uploadedKeys.delete(id)
      throw err
    }
    uploadedKeys.delete(id)
    try { await markSubmitted(id, submitted && submitted.job_id) } catch (_) { /* best effort */ }
    try { await discard(id) } catch (_) { /* marked submitted: pending() finishes it */ }
    return submitted
  }

  return { available, start, stop, pause, resume, status, pending, discard, markSubmitted, uploadRecording, sendRecording }
}

const nativeRecorder = createNativeRecorder({
  isNative: () => Capacitor.isNativePlatform(),
  hasPlugin: () => Capacitor.isPluginAvailable(PLUGIN_NAME),
  getPlugin: () => registerPlugin(PLUGIN_NAME),
})

export default nativeRecorder
