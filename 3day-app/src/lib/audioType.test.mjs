// node --test src/lib/audioType.test.mjs  (pure helper; no DOM, no network)
import test from 'node:test'
import assert from 'node:assert/strict'
import { AUDIO_CONTENT_TYPES, audioUploadType, baseType } from './audioType.js'

const file = (name, type) => ({ name, type, size: 1234 })   // File-like (name + type)

test('F-119: empty / generic type on a supported file resolves from the extension', () => {
  for (const type of ['', 'application/octet-stream', 'APPLICATION/OCTET-STREAM', undefined]) {
    assert.equal(audioUploadType(file('Voice Memo.m4a', type)), 'audio/mp4')
    assert.equal(audioUploadType(file('call.MP3', type)), 'audio/mpeg')
    assert.equal(audioUploadType(file('room.wav', type)), 'audio/wav')
    assert.equal(audioUploadType(file('a.aac', type)), 'audio/aac')
    assert.equal(audioUploadType(file('a.ogg', type)), 'audio/ogg')
    assert.equal(audioUploadType(file('a.webm', type)), 'audio/webm')
  }
  // an odd platform alias that is not on the list -> the extension decides
  assert.equal(audioUploadType(file('a.aac', 'audio/vnd.dlna.adts')), 'audio/aac')
  assert.equal(audioUploadType(file('a.m4a', 'video/mp4')), 'audio/mp4')
})

test('F-119: an allowed browser type is kept (codec params dropped), recorder blobs unchanged', () => {
  assert.equal(audioUploadType({ type: 'audio/webm;codecs=opus' }), 'audio/webm')
  assert.equal(audioUploadType({ type: 'audio/mp4' }), 'audio/mp4')
  assert.equal(audioUploadType({ type: 'audio/ogg; codecs=opus' }), 'audio/ogg')
  assert.equal(audioUploadType(file('Voice Memo.m4a', 'audio/x-m4a')), 'audio/x-m4a')
  assert.equal(audioUploadType(file('x.webm', 'video/webm')), 'video/webm')
})

test('F-119: unsupported files are NOT turned into audio (the server refuses them)', () => {
  assert.equal(audioUploadType(file('notes.txt', 'text/plain')), 'text/plain')
  assert.equal(audioUploadType(file('notes.txt', '')), 'application/octet-stream')
  assert.equal(audioUploadType(file('movie.mp4', 'video/mp4')), 'video/mp4')
  assert.equal(audioUploadType(file('no-extension', '')), 'application/octet-stream')
  assert.equal(audioUploadType(file('quote.pdf', 'application/pdf')), 'application/pdf')
  assert.equal(audioUploadType(null), 'application/octet-stream')
  for (const t of ['text/plain', 'application/octet-stream', 'video/mp4', 'application/pdf']) {
    assert.equal(AUDIO_CONTENT_TYPES.has(t), false)
  }
})

test('F-119: presign and PUT use one value, and Retry (same File) resolves the same again', () => {
  const memo = file('Voice Memo.m4a', '')
  const attempt = () => {
    const contentType = audioUploadType(memo)        // App.handleSubmitAsync
    return { presign: contentType, put: contentType }
  }
  const first = attempt()
  const retry = attempt()
  assert.deepEqual(first, { presign: 'audio/mp4', put: 'audio/mp4' })
  assert.deepEqual(retry, first)
  assert.ok(AUDIO_CONTENT_TYPES.has(first.presign))
})

test('baseType', () => {
  assert.equal(baseType(' Audio/WebM ; codecs=opus'), 'audio/webm')
  assert.equal(baseType(undefined), '')
})
