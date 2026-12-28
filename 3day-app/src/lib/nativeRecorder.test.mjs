// node --test src/lib/nativeRecorder.test.mjs  (fake plugin; no Capacitor, no network)
import test from 'node:test'
import assert from 'node:assert/strict'
import nativeRecorder, { createNativeRecorder, CONTENT_TYPE, recorderErrorMessage, stoppedOutside } from './nativeRecorder.js'

function fakePlugin({ uploadResults = [] } = {}) {
  const calls = []
  const listeners = []
  const results = [...uploadResults]
  return {
    calls,
    listeners,
    async addListener(name, fn) {
      calls.push(['addListener', name])
      listeners.push(fn)
      return { remove: async () => { calls.push(['removeListener', name]) } }
    },
    async upload(opts) {
      calls.push(['upload', opts])
      listeners.forEach((fn) => fn({ id: opts.id, fraction: 0.5 }))
      const r = results.length ? results.shift() : 'ok'
      if (r !== 'ok') throw r
      return { status: 200 }
    },
    async discard(opts) { calls.push(['discard', opts]) },
    async markSubmitted(opts) { calls.push(['markSubmitted', opts]) },
    async pending() { calls.push(['pending']); return { recordings: [{ id: 'rec-1' }] } },
  }
}

const env = (plugin, extra = {}) => ({
  isNative: () => true, hasPlugin: () => true, getPlugin: () => plugin, sleep: async () => {}, ...extra,
})
const codeErr = (code, extra = {}) => Object.assign(new Error(code), { code, ...extra })

test('available() is false without the plugin, on web, and when Capacitor throws', () => {
  const plugin = fakePlugin()
  assert.equal(createNativeRecorder(env(plugin, { hasPlugin: () => false })).available(), false)
  assert.equal(createNativeRecorder(env(plugin, { isNative: () => false })).available(), false)
  assert.equal(createNativeRecorder(env(plugin, { hasPlugin: () => { throw new Error('x') } })).available(), false)
  assert.equal(createNativeRecorder(env(plugin)).available(), true)
})

test('the real default instance is not available under Node (web platform, no plugin header)', () => {
  assert.equal(nativeRecorder.available(), false)
})

test('getPlugin is not called just to check availability', () => {
  let got = 0
  const r = createNativeRecorder({ isNative: () => false, hasPlugin: () => false, getPlugin: () => { got += 1 } })
  r.available()
  assert.equal(got, 0)
})

test('uploadRecording: a fresh URL each attempt, success on the 3rd, never discards', async () => {
  const plugin = fakePlugin({ uploadResults: [codeErr('UPLOAD_HTTP', { data: { status: 403 } }), codeErr('UPLOAD_NETWORK'), 'ok'] })
  const r = createNativeRecorder(env(plugin))
  const asked = []
  const progress = []
  await r.uploadRecording('rec-1', async (attempt) => { asked.push(attempt); return { url: `https://r2/u${attempt}`, contentType: CONTENT_TYPE } },
    (f) => progress.push(f))
  assert.deepEqual(asked, [1, 2, 3])
  const uploads = plugin.calls.filter((c) => c[0] === 'upload').map((c) => c[1].url)
  assert.deepEqual(uploads, ['https://r2/u1', 'https://r2/u2', 'https://r2/u3'])
  assert.equal(plugin.calls.some((c) => c[0] === 'discard'), false)
  assert.deepEqual(progress, [0.5, 0.5, 0.5])
  await new Promise((r) => setTimeout(r, 0))
  assert.deepEqual(plugin.calls.at(-1), ['removeListener', 'uploadProgress'])
})

test('uploadRecording gives up after 3 attempts with the last error; listener removed; no discard', async () => {
  const errs = [codeErr('UPLOAD_NETWORK'), codeErr('UPLOAD_NETWORK'), codeErr('UPLOAD_HTTP'), 'ok']
  const plugin = fakePlugin({ uploadResults: errs })
  const sleeps = []
  const r = createNativeRecorder(env(plugin, { sleep: async (ms) => { sleeps.push(ms) } }))
  await assert.rejects(r.uploadRecording('rec-1', async () => ({ url: 'https://r2/x', contentType: CONTENT_TYPE }), () => {}),
    (e) => e.code === 'UPLOAD_HTTP')
  assert.equal(plugin.calls.filter((c) => c[0] === 'upload').length, 3)
  assert.deepEqual(sleeps, [2000, 5000])
  assert.equal(plugin.calls.some((c) => c[0] === 'discard'), false)
  await new Promise((r) => setTimeout(r, 0))
  assert.deepEqual(plugin.calls.at(-1), ['removeListener', 'uploadProgress'])
})

test('uploadRecording never blocks on a progress listener that never settles (or throws)', async () => {
  const plugin = fakePlugin()
  plugin.addListener = () => new Promise(() => {})          // Capacitor: rejected registration hangs
  await createNativeRecorder(env(plugin)).uploadRecording('rec-1', async () => ({ url: 'u', contentType: CONTENT_TYPE }), () => {})
  const plugin2 = fakePlugin()
  plugin2.addListener = () => { throw new Error('not implemented') }
  await createNativeRecorder(env(plugin2)).uploadRecording('rec-1', async () => ({ url: 'u', contentType: CONTENT_TYPE }), () => {})
  assert.equal(plugin.calls.filter((c) => c[0] === 'upload').length, 1)
  assert.equal(plugin2.calls.filter((c) => c[0] === 'upload').length, 1)
})

test('uploadRecording: a permanent error (EMPTY, or a 413 from the presign) is not retried', async () => {
  const plugin = fakePlugin({ uploadResults: [codeErr('EMPTY')] })
  const r = createNativeRecorder(env(plugin))
  await assert.rejects(r.uploadRecording('rec-1', async () => ({ url: 'u', contentType: CONTENT_TYPE })), (e) => e.code === 'EMPTY')
  assert.equal(plugin.calls.filter((c) => c[0] === 'upload').length, 1)

  const plugin2 = fakePlugin()
  const r2 = createNativeRecorder(env(plugin2))
  let n = 0
  await assert.rejects(r2.uploadRecording('rec-1', async () => { n += 1; throw Object.assign(new Error('too big'), { status: 413 }) }),
    (e) => e.status === 413)
  assert.equal(n, 1)
  // a 5xx / network failure of the presign IS retried
  let m = 0
  await assert.rejects(r2.uploadRecording('rec-1', async () => { m += 1; throw Object.assign(new Error('down'), { status: 503 }) }))
  assert.equal(m, 3)
})

function fakeApi(order, { submitFails = false, failStatus = 503 } = {}) {
  let n = 0
  return {
    async requestUploadUrl(args) {
      n += 1
      order.push(['presign', args])
      return { upload_url: `https://r2/put${n}`, audio_key: `consultations/k${n}.m4a` }
    },
    async submitConsultationJob(args) {
      order.push(['submit', args])
      if (submitFails && (submitFails === true || submitFails-- > 0)) throw Object.assign(new Error('server down'), { status: failStatus })
      return { job_id: 'job-1', status: 'queued' }
    },
  }
}

test('sendRecording: presign audio/mp4 <id>.m4a + size -> upload -> submit (record source, last key) -> discard last', async () => {
  const plugin = fakePlugin({ uploadResults: [codeErr('UPLOAD_NETWORK'), 'ok'] })
  const r = createNativeRecorder(env(plugin))
  const order = []
  const customer = { id: 42, display_name: 'Pat' }
  let uploaded = 0
  const res = await r.sendRecording({ id: 'rec-1', size: 1000, customer, api: fakeApi(order), onUploaded: () => { uploaded += 1 } })
  assert.deepEqual(res, { job_id: 'job-1', status: 'queued' })
  assert.equal(uploaded, 1)
  assert.deepEqual(order[0], ['presign', { filename: 'rec-1.m4a', contentType: 'audio/mp4', customerId: 42, size: 1000 }])
  const submit = order.find((o) => o[0] === 'submit')[1]
  assert.deepEqual(submit, { audioKey: 'consultations/k2.m4a', customer, source: '3day-app-record' })
  assert.deepEqual(plugin.calls.at(-1), ['discard', { id: 'rec-1' }])
  // F-185: marked submitted (with the job id) right before the discard
  assert.deepEqual(plugin.calls.at(-2), ['markSubmitted', { id: 'rec-1', jobId: 'job-1' }])
  // discard strictly after the submit
  assert.equal(plugin.calls.filter((c) => c[0] === 'discard').length, 1)
})

test('sendRecording: submit fails -> rejects, recording NOT discarded or marked', async () => {
  const plugin = fakePlugin()
  const r = createNativeRecorder(env(plugin))
  await assert.rejects(r.sendRecording({ id: 'rec-1', size: 10, customer: null, api: fakeApi([], { submitFails: true }) }),
    (e) => e.status === 503)
  assert.equal(plugin.calls.some((c) => c[0] === 'discard'), false)
  assert.equal(plugin.calls.some((c) => c[0] === 'markSubmitted'), false)
})

test('sendRecording: upload fails 3 times -> no submit, no discard', async () => {
  const e = codeErr('UPLOAD_NETWORK')
  const plugin = fakePlugin({ uploadResults: [e, e, e] })
  const r = createNativeRecorder(env(plugin))
  const order = []
  await assert.rejects(r.sendRecording({ id: 'rec-1', size: 10, customer: null, api: fakeApi(order) }))
  assert.equal(order.filter((o) => o[0] === 'submit').length, 0)
  assert.equal(plugin.calls.some((c) => c[0] === 'discard'), false)
})

test('sendRecording: a failed discard after a created job still resolves', async () => {
  const plugin = fakePlugin()
  plugin.discard = async () => { throw codeErr('NOT_FOUND') }
  const r = createNativeRecorder(env(plugin))
  const res = await r.sendRecording({ id: 'rec-1', size: 0, customer: null, api: fakeApi([]) })
  assert.equal(res.job_id, 'job-1')
})

test('sendRecording omits a non-positive size (server treats size as optional)', async () => {
  const order = []
  const r = createNativeRecorder(env(fakePlugin()))
  await r.sendRecording({ id: 'rec-9', size: 0, customer: null, api: fakeApi(order) })
  assert.equal(order[0][1].size, undefined)
})

test('pending() unwraps recordings; errors map to plain words', async () => {
  const r = createNativeRecorder(env(fakePlugin()))
  assert.deepEqual(await r.pending(), [{ id: 'rec-1' }])
  assert.match(recorderErrorMessage(codeErr('MIC_DENIED')), /Settings/)
  assert.match(recorderErrorMessage(codeErr('UPLOAD_NETWORK')), /still saved on this phone/)
  assert.equal(recorderErrorMessage(new Error('x')), 'x')
})

test('sendRecording Retry after a failed submit reuses the uploaded key (no second upload)', async () => {
  const plugin = fakePlugin()
  const r = createNativeRecorder(env(plugin))
  const order = []
  const api = fakeApi(order, { submitFails: 1 })
  await assert.rejects(r.sendRecording({ id: 'rec-1', size: 10, customer: null, api }))
  const res = await r.sendRecording({ id: 'rec-1', size: 10, customer: null, api })
  assert.equal(res.job_id, 'job-1')
  assert.equal(plugin.calls.filter((c) => c[0] === 'upload').length, 1)
  assert.equal(order.filter((o) => o[0] === 'presign').length, 1)
  const submits = order.filter((o) => o[0] === 'submit').map((o) => o[1].audioKey)
  assert.deepEqual(submits, ['consultations/k1.m4a', 'consultations/k1.m4a'])
  // after a created job the key is forgotten: a later send of the same id uploads again
  await r.sendRecording({ id: 'rec-1', size: 10, customer: null, api })
  assert.equal(plugin.calls.filter((c) => c[0] === 'upload').length, 2)
})

test('sendRecording: a submit refused with 404 (object gone) uploads again on Retry', async () => {
  const plugin = fakePlugin()
  const r = createNativeRecorder(env(plugin))
  const api = fakeApi([], { submitFails: 1, failStatus: 404 })
  await assert.rejects(r.sendRecording({ id: 'rec-2', size: 10, customer: null, api }))
  await r.sendRecording({ id: 'rec-2', size: 10, customer: null, api })
  assert.equal(plugin.calls.filter((c) => c[0] === 'upload').length, 2)
  assert.equal(plugin.calls.filter((c) => c[0] === 'discard').length, 1)
})

test('F-185: markSubmitted failing still discards; SUBMITTED upload is permanent (not retried)', async () => {
  const plugin = fakePlugin()
  plugin.markSubmitted = async () => { throw codeErr('NOT_FOUND') }
  const r = createNativeRecorder(env(plugin))
  await r.sendRecording({ id: 'rec-3', size: 10, customer: null, api: fakeApi([]) })
  assert.equal(plugin.calls.filter((c) => c[0] === 'discard').length, 1)

  const plugin2 = fakePlugin({ uploadResults: [codeErr('SUBMITTED')] })
  const order = []
  await assert.rejects(createNativeRecorder(env(plugin2)).sendRecording({ id: 'rec-4', size: 10, customer: null, api: fakeApi(order) }),
    (e) => e.code === 'SUBMITTED')
  assert.equal(plugin2.calls.filter((c) => c[0] === 'upload').length, 1)
  assert.equal(order.filter((o) => o[0] === 'submit').length, 0)
  assert.match(recorderErrorMessage(codeErr('SUBMITTED')), /already sent/)
})

test('C2: stoppedOutside lands a lock-screen / 4 h stop on "Recording ready" only after a live state', () => {
  const idle = { state: 'idle', autoStoppedId: 'rec-9' }
  for (const prev of ['recording', 'paused', 'interrupted', 'stopping']) assert.equal(stoppedOutside(prev, idle), 'rec-9')
  assert.equal(stoppedOutside(null, idle), null)          // never saw it live: it is in the Unsent list
  assert.equal(stoppedOutside('idle', idle), null)
  assert.equal(stoppedOutside('recording', { state: 'idle' }), null)   // our own Stop button
  assert.equal(stoppedOutside('recording', { state: 'paused', autoStoppedId: 'rec-9' }), null)
  assert.equal(stoppedOutside('recording', null), null)
})

test('C2: pause() calls the plugin', async () => {
  const plugin = fakePlugin()
  plugin.pause = async () => { plugin.calls.push(['pause']); return { state: 'paused' } }
  const res = await createNativeRecorder(env(plugin)).pause()
  assert.equal(res.state, 'paused')
  assert.deepEqual(plugin.calls.at(-1), ['pause'])
})
