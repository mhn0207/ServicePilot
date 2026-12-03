import test from 'node:test'
import assert from 'node:assert/strict'
import { createReviewDesk, initialDesk } from '../src/lib/reviewDesk.js'
import { decideReview, requestReview, requestReviewQueue } from '../src/lib/api.js'

const settings = { endpoint: '/api/servicepilot', userId: 'u1001', pythonToken: 'test' }
const pending = { review_id: 'RFD-1', status: 'pending_manual_review' }
const approved = { ...pending, status: 'approved', reason: '两笔流水已核对' }

test('customer, queue and decisions use different authenticated API routes', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push([url, options])
    return Response.json({})
  })
  await requestReview(settings, 'RFD-1')
  await requestReview(settings, 'RFD-1', true)
  await requestReviewQueue(settings, 'pending_manual_review', 10, 10)
  await decideReview(settings, 'RFD-1', 'approved', approved.reason)
  assert.deepEqual(calls.map(([url]) => url), ['/api/servicepilot/sandbox/refund-reviews/RFD-1',
    '/api/servicepilot/admin/refund-reviews/RFD-1', '/api/servicepilot/admin/refund-reviews?status=pending_manual_review&offset=10&limit=10',
    '/api/servicepilot/admin/refund-reviews/RFD-1/decision'])
  assert.equal(calls[3][1].method, 'POST')
  assert.deepEqual(JSON.parse(calls[3][1].body), {decision: 'approved', reason: approved.reason})
  assert.ok(calls.every(([, opts]) => opts.headers.get('Authorization') === 'Bearer test'))
})

test('terminal conflict and unknown result block resubmission until a fresh read', async () => {
  for (const status of [409, 503, undefined]) {
    const state = initialDesk()
    let writes = 0
    const desk = createReviewDesk(settings, state, { get: async () => approved,
      decide: async () => { writes++; throw Object.assign(new Error(), { status }) } })
    Object.assign(state, { admin: true, detail: pending, decision: 'approved', reason: approved.reason })
    await desk.submit()
    await desk.submit()
    assert.equal(writes, 1)
    assert.equal(state.needsRefresh, true)
    await desk.open('rfd-1')
    assert.equal(state.detail.status, 'approved')
    await desk.submit()
    assert.equal(writes, 1)
  }
})

test('only an explicit admin decision submits; completed decision refreshes queue', async () => {
  const state = initialDesk(), calls = []
  const desk = createReviewDesk(settings, state, { get: async () => pending,
    decide: async (...args) => { calls.push(args.slice(1)); return approved },
    queue: async () => ({ items: [], total: 0 }) })
  Object.assign(state, { detail: pending, decision: 'approved', reason: approved.reason })
  await desk.submit()
  assert.deepEqual(calls, [])
  state.admin = true
  await Promise.all([desk.submit(), desk.submit()])
  assert.deepEqual(calls, [['RFD-1', 'approved', approved.reason]])
  assert.equal(state.detail.status, 'approved')
  assert.equal(state.total, 0)
})

test('switching accounts ignores stale admin evidence', async () => {
  const state = initialDesk()
  let resolve
  const desk = createReviewDesk(settings, state, {get: () => new Promise(done => { resolve = done })})
  desk.reset(true)
  const reading = desk.open('RFD-1')
  desk.reset()
  resolve(pending)
  await reading
  assert.deepEqual(state, initialDesk())
})

test('a malformed customer review number gives a correction hint', async () => {
  const state = initialDesk()
  const desk = createReviewDesk(settings, state, { get: async () => {
    throw Object.assign(new Error('invalid review id'), { status: 422 })
  } })
  await desk.open('RFD-123')
  assert.match(state.error, /RFD-.*完整编号/)
  assert.equal(state.detail, null)
})
