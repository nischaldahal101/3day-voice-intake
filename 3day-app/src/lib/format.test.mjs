// node --test src/lib/format.test.mjs  (pure helpers; no DOM, no network)
import test from 'node:test'
import assert from 'node:assert/strict'
import { rateLimitMessage } from './format.js'
import { safeExceptionValue } from './sentryPrivacy.js'

test('S3: rate-limit message is short and friendly, minutes rounded up', () => {
  assert.equal(rateLimitMessage(), 'Too many requests. Wait a minute and try again.')
  assert.equal(rateLimitMessage(null), 'Too many requests. Wait a minute and try again.')
  assert.equal(rateLimitMessage('abc'), 'Too many requests. Wait a minute and try again.')
  assert.equal(rateLimitMessage(30), 'Too many requests. Wait a minute and try again.')
  assert.equal(rateLimitMessage(61), 'Too many requests. Wait 2 minutes and try again.')
  assert.equal(rateLimitMessage('3590'), 'Too many requests. Wait 60 minutes and try again.')
  assert.equal(rateLimitMessage(99999), 'Too many requests. Wait 60 minutes and try again.')
})

test('S3: the rate-limit message is kept readable in Sentry', () => {
  for (const m of [rateLimitMessage(), rateLimitMessage(600)]) {
    assert.equal(safeExceptionValue(m), m)
  }
})
