import test from 'node:test'
import assert from 'node:assert/strict'
import {
  createInitialSettings, saveSettings, newRequestId, requestChat, recoverableChatId, requestHealth, requestHistory,
  requestSearch, addKnowledge, uploadKnowledge, requestToolTrace, runEvaluation,
  requestKnowledgeDocuments, requestKnowledgeDocument, deleteKnowledgeDocument
} from '../src/lib/api.js'

test('knowledge administration sends the current token and previewed version', async t => {
  const calls=[]
  replaceGlobal(t,'fetch',async(url,options)=>{calls.push({url,options});return json({documents:[],deleted_chunks:1})})
  const config={endpoint:'/api/zhiying',userId:'admin',pythonToken:'admin-token'}
  await requestKnowledgeDocuments(config)
  await requestKnowledgeDocument(config,'a'.repeat(64))
  await deleteKnowledgeDocument(config,'a'.repeat(64),'b'.repeat(64))
  assert.equal(calls[0].url,'/api/zhiying/knowledge/documents')
  assert.equal(calls[2].options.method,'DELETE')
  assert.equal(new URL(calls[2].url,'http://local').searchParams.get('expected_version'),'b'.repeat(64))
  assert.ok(calls.every(c=>new Headers(c.options.headers).get('authorization')==='Bearer admin-token'))
})

test('history uses current identity, encoded conversation and access token', t => {
  replaceGlobal(t, 'fetch', async (url, options) => {
    const parsed = new URL(url, 'http://local')
    assert.equal(parsed.searchParams.get('conv_id'), 'a/b & c')
    assert.equal(parsed.searchParams.get('user_id'), 'alice')
    assert.equal(parsed.searchParams.get('include_request_ids'), 'true')
    assert.equal(new Headers(options.headers).get('authorization'), 'Bearer test-token')
    return json({ messages: [] })
  })
  return requestHistory({endpoint:'/api/zhiying',userId:'alice',conversationId:'a/b & c',pythonToken:'test-token'})
})

function storage() {
  const data = new Map()
  return {
    data,
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, String(value)),
    removeItem: key => data.delete(key)
  }
}

function replaceGlobal(t, name, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, name)
  Object.defineProperty(globalThis, name, { configurable: true, value })
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, name, previous)
    else delete globalThis[name]
  })
}

const settings = { endpoint: '/api/zhiying/', userId: 'u-test', conversationId: 'c-test', pythonToken: 'access-token' }
const json = (data, status = 200) => new Response(JSON.stringify(data), { status })

test('migrates the Python endpoint without reusing a legacy non-Python conversation or persisting tokens', t => {
  const local = storage()
  replaceGlobal(t, 'localStorage', local)
  const session = storage()
  replaceGlobal(t, 'sessionStorage', session)
  local.setItem('zhiying.frontend.settings', JSON.stringify({
    backend: 'legacy', endpoints: { python: '/python-service' },
    userId: 'alice', conversationId: 'legacy-conversation', pythonToken: 'old-token'
  }))
  const migrated = createInitialSettings()
  assert.deepEqual(migrated, { endpoint: '/python-service', userId: 'alice', conversationId: '', pythonToken: '' })
  saveSettings({ ...migrated, pythonToken: 'secret' })
  assert.deepEqual(JSON.parse(local.getItem('servicepilot.frontend.settings')), {
    endpoint: '/python-service', userId: 'alice'
  })
  assert.deepEqual(JSON.parse(session.getItem('servicepilot.frontend.tab')), {
    endpoint: '/python-service', userId: 'alice', conversationId: ''
  })
  session.data.clear()
  local.setItem('servicepilot.frontend.settings', 'null')
  local.setItem('zhiying.frontend.settings', 'null')
  assert.equal(createInitialSettings().endpoint, '/api/servicepilot')
})

test('another tab starting a new conversation cannot hide a pending request after refresh', async t => {
  const local = storage()
  const tabA = storage(), tabB = storage()
  let activeTab = tabA
  replaceGlobal(t, 'localStorage', local)
  replaceGlobal(t, 'sessionStorage', {
    getItem: key => activeTab.getItem(key),
    setItem: (key, value) => activeTab.setItem(key, value),
    removeItem: key => activeTab.removeItem(key)
  })
  local.setItem('servicepilot.frontend.settings', JSON.stringify({
    endpoint: settings.endpoint, userId: settings.userId, conversationId: 'legacy-a'
  }))
  const first = await import('../src/lib/api.js?tab-a-before-reload')
  const a = { ...first.createInitialSettings(), pythonToken: settings.pythonToken }
  assert.equal(a.conversationId, 'legacy-a')
  let lostId
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    lostId = JSON.parse(options.body).client_request_id
    throw new Error('connection lost')
  })
  const message = '确认提交退款核验 ORD-20261024'
  await assert.rejects(first.requestChat(a, message), /connection lost/)
  activeTab = tabB
  saveSettings({ ...createInitialSettings(), conversationId: 'conv-b' })
  assert.equal(createInitialSettings().conversationId, 'conv-b')
  activeTab = tabA
  const refreshed = await import('../src/lib/api.js?tab-a-after-reload')
  const restored = refreshed.createInitialSettings()
  assert.equal(restored.conversationId, 'legacy-a')
  assert.equal(restored.pythonToken, '')
  assert.equal(await refreshed.recoverableChatId({ ...restored, pythonToken: a.pythonToken }, message), lostId)
})

test('Python chat retry reuses its request ID, maps snake_case fields and sends access token', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({ url, options, body: JSON.parse(options.body) })
    if (calls.length === 1) return json({ detail: 'temporarily unavailable' }, 503)
    return json({ conv_id: 'c-python', request_id: 'r-python', response: '回复', intent: 'refund',
      agent_type: 'billing', primary_agent: 'billing', knowledge_used: true,
      latency_ms: 123, status: 'partial', retryable: false })
  })
  await assert.rejects(requestChat(settings, '退款规则'), /503/)
  const reply = await requestChat(settings, '退款规则', { retryId: calls[0].body.client_request_id })
  assert.equal(calls[0].url, '/api/zhiying/chat')
  assert.equal(calls[0].options.headers.get('Authorization'), 'Bearer access-token')
  assert.equal(calls[0].body.conv_id, 'c-test')
  assert.equal(calls[0].body.user_id, 'u-test')
  assert.ok(calls[0].body.client_request_id)
  assert.equal(calls[0].body.client_request_id, calls[1].body.client_request_id)
  assert.equal(reply.conversationId, 'c-python')
  assert.equal(reply.requestId, 'r-python')
  assert.equal(reply.knowledgeUsed, true)
  assert.equal(reply.status, 'partial')
  await requestChat(settings, '退款规则')
  assert.notEqual(calls[1].body.client_request_id, calls[2].body.client_request_id)
})

test('chat progress handles fragmented UTF-8, and a disconnect retains the request ID', async t => {
  const calls = []
  const chunks = new TextEncoder().encode('event: stage\r\ndata: {"step":"tool_call","tool":"核对"}\r\n\r\n')
  const split = chunks.indexOf(0xe6)
  assert.ok(split > 0)
  const streamHeaders = { 'Content-Type': 'text/event-stream; charset=utf-8' }
  let interruptedStream
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({ url, options, body: JSON.parse(options.body) })
    if (calls.length === 1) {
      return new Response(new ReadableStream({
        start(controller) {
          interruptedStream = controller
          controller.enqueue(chunks.slice(0, split + 1))
          controller.enqueue(chunks.slice(split + 1))
        }
      }), { headers: streamHeaders })
    }
    return new Response('event: stage\ndata: {"step":"replayed"}\n\nevent: final\ndata: {"request_id":"r","conv_id":"c","response":"已保存"}\n\n', {
      headers: streamHeaders
    })
  })
  const stages = []
  const first = requestChat(settings, '断流重试', {
    onStage(stage) {
      stages.push(stage)
      interruptedStream.close()
    }
  })
  await assert.rejects(first, /最终结果返回前中断/)
  assert.deepEqual(stages, [{ step: 'tool_call', tool: '核对' }])
  const reply = await requestChat(settings, '断流重试', {
    retryId: calls[0].body.client_request_id, onStage: stage => stages.push(stage)
  })
  assert.equal(reply.response, '已保存')
  assert.equal(reply.replayed, true)
  assert.equal(reply.clientRequestId, calls[0].body.client_request_id)
  assert.deepEqual(stages.at(-1), { step: 'replayed' })
  assert.equal(calls[0].url, '/api/zhiying/chat/stream')
  assert.equal(calls[0].options.headers.get('Authorization'), 'Bearer access-token')
  assert.deepEqual(calls[0].body, calls[1].body)
})

test('a fresh page module recovers an unfinished chat ID without storing the message or token', async t => {
  const session = storage()
  const writes = []
  const save = session.setItem
  session.setItem = (key, value) => { writes.push([key, value]); save(key, value) }
  replaceGlobal(t, 'sessionStorage', session)
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push(JSON.parse(options.body))
    if (calls.length === 1) throw new Error('connection lost')
    return json({ conv_id: 'c-python', request_id: 'r-python', response: '已恢复' })
  })
  const first = await import('../src/lib/api.js?chat-before-refresh')
  const refreshed = await import('../src/lib/api.js?chat-after-refresh')
  const message = '刷新后重试此消息'
  await assert.rejects(first.requestChat(settings, message), /connection lost/)
  assert.equal(writes.length, 1)
  const saved = JSON.stringify(writes)
  assert.ok(!saved.includes(message) && !saved.includes(settings.pythonToken))
  const retryId = await refreshed.recoverableChatId(settings, message)
  assert.equal(retryId, calls[0].client_request_id)
  assert.equal(await refreshed.recoverableChatId({ ...settings, pythonToken: 'other' }, message), null)
  assert.equal(await refreshed.recoverableChatId(settings, '不同的问题'), null)
  await refreshed.requestChat(settings, message, { retryId })
  assert.equal(await refreshed.recoverableChatId(settings, message), null)
  await refreshed.requestChat(settings, message)
  assert.equal(calls[0].client_request_id, calls[1].client_request_id)
  assert.notEqual(calls[1].client_request_id, calls[2].client_request_id)
})

test('fresh sends never replay an earlier lost status query, including after another turn', async t => {
  replaceGlobal(t, 'sessionStorage', storage())
  const received = new Map(), ids = []
  let status = 'pending'
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    const { client_request_id: id } = JSON.parse(options.body)
    ids.push(id)
    if (!received.has(id)) received.set(id, status)
    if (ids.length === 1) throw new Error('reply lost after commit')
    return json({ conv_id: 'c', response: received.get(id) })
  })
  const message = '我的核验单处理好了吗'
  await assert.rejects(requestChat(settings, message), /reply lost/)
  assert.equal(await recoverableChatId(settings, message), ids[0])
  // A fresh send with identical text immediately after a failure is also a new turn.
  await requestChat(settings, message)
  await requestChat(settings, '现在更新进度')
  status = 'approved'
  const answer = await requestChat(settings, message)
  assert.equal(answer.response, 'approved')
  assert.equal(new Set(ids).size, 4)
})

test('an expired or superseded chat retry does not send another request', async t => {
  replaceGlobal(t, 'sessionStorage', storage())
  let posts = 0
  t.mock.method(globalThis, 'fetch', async () => { posts++; throw new Error('disconnected') })
  await assert.rejects(requestChat(settings, '轮次 A'), /disconnected/)
  const retryId = await recoverableChatId(settings, '轮次 A')
  await assert.rejects(requestChat(settings, '不同内容', {retryId}), /不符/)
  assert.equal(posts, 1)
  await assert.rejects(requestChat(settings, '轮次 B'), /disconnected/)
  await assert.rejects(requestChat(settings, '轮次 A', {retryId}), /不符/)
  const secondId = await recoverableChatId(settings, '轮次 B')
  const nextDay = Date.now() + 24 * 60 * 60 * 1000
  t.mock.method(Date, 'now', () => nextDay)
  await assert.rejects(requestChat(settings, '轮次 B', {retryId:secondId}), /过期/)
  assert.equal(posts, 2)
})

test('chat falls back to legacy only when the stream route is unavailable', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({ url, body: JSON.parse(options.body) })
    if (calls.length === 1) return json({ detail: 'Not Found' }, 404)
    if (calls.length === 2) return json({ conv_id: 'c', request_id: 'r', response: '原接口回复' })
    return new Response('event: error\ndata: {"status":503,"detail":"先核验结果","retryable":false}\n\n', {
      headers: { 'Content-Type': 'text/event-stream' }
    })
  })
  assert.equal((await requestChat(settings, '旧服务', { onStage() {} })).response, '原接口回复')
  assert.equal(calls[1].url, '/api/zhiying/chat')
  assert.deepEqual(calls[0].body, calls[1].body)
  await assert.rejects(requestChat(settings, '禁止重放', { onStage() {} }), {
    message: '先核验结果', status: 503, retryable: false
  })
  assert.equal(calls.length, 3)
})

test('knowledge, upload and trace requests follow the Python API contract', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({ url, options })
    return json(url.includes('/trace/') ? { request_id: 'r/1', found: true,
      trace: { tools_used: ['search_knowledge_base'], tool_calls: [{ tool_name: 'search_knowledge_base' }] } } : { status: 'ok', success: true, results: [] })
  })
  await requestHealth(settings)
  await requestSearch(settings, '退款 规则', 3)
  const documents = [{ title: '规则', content: '七天内申请' }]
  await addKnowledge(settings, documents)
  await uploadKnowledge(settings, new File(['测试知识'], 'test.md', { type: 'text/markdown' }))
  const trace = await requestToolTrace(settings, 'r/1')
  assert.equal(calls[0].url, '/api/zhiying/health')
  assert.equal(new URL(calls[1].url, 'http://test').searchParams.get('query'), '退款 规则')
  assert.equal(calls[1].options.method, 'POST')
  assert.deepEqual(JSON.parse(calls[2].options.body), { documents })
  assert.equal(calls[3].options.body.get('file').name, 'test.md')
  assert.equal(calls[3].options.headers.has('Content-Type'), false)
  assert.equal(calls[4].url, '/api/zhiying/trace/tool/r%2F1')
  assert.deepEqual(trace.trace.toolsUsed, ['search_knowledge_base'])
  assert.equal(trace.trace.toolCalls.length, 1)
})

test('resumes a Python evaluation job without submitting again and clears the completed job', async t => {
  const session = storage()
  replaceGlobal(t, 'sessionStorage', session)
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({ url, options })
    return json(url.endsWith('/eval/run') ? { job_id: 'python-job', status: 'queued' }
      : { job_id: 'python-job', status: 'completed', result: { total: 3 } })
  })
  assert.equal(await runEvaluation(settings, null, { isCurrent: () => false }), null)
  assert.equal(JSON.parse([...session.data.values()][0]).jobId, 'python-job')
  assert.deepEqual(await runEvaluation(settings, null, { interval: 0 }), { total: 3 })
  assert.deepEqual(calls.map(call => call.url), ['/api/zhiying/eval/run', '/api/zhiying/eval/jobs/python-job'])
  assert.equal(session.data.size, 0)
})

test('a known evaluation marked pending is resubmitted using the original operation ID', async t => {
  const session = storage(), posts = []
  replaceGlobal(t, 'sessionStorage', session)
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (!url.endsWith('/eval/run')) {
      assert.match(url, /\/eval\/jobs\/python-job$/)
      return json({ detail: '原评测尚未确认开始', code: 'eval_submission_pending' }, 503)
    }
    posts.push(options.headers.get('Idempotency-Key'))
    return json(posts.length === 1 ? { job_id: 'python-job', status: 'queued' }
      : { job_id: 'python-job', status: 'completed', result: { total: 1 } })
  })
  await assert.rejects(runEvaluation(settings, null, { interval: 0 }), /使用原操作编号/)
  assert.equal(posts.length, 1)
  const operation = JSON.parse([...session.data.values()][0])
  assert.equal(operation.id, posts[0])
  assert.equal(operation.jobId, undefined)
  assert.deepEqual(await runEvaluation(settings), { total: 1 })
  assert.deepEqual(posts, [operation.id, operation.id])
  assert.equal(session.data.size, 0)
})

for (const replace of [false, true]) test(`interrupted evaluation: ${replace ? 'explicit replacement' : 'recover original report'}`, async t => {
  const session = storage(), posts = []
  let reads = 0
  replaceGlobal(t, 'sessionStorage', session)
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/eval/run')) {
      posts.push(options.headers.get('Idempotency-Key'))
      return json(posts.length === 1 ? {job_id:'old', status:'queued'}
        : {job_id:'new', status:'completed', result:{total:1}})
    }
    return json(++reads === 1 ? {job_id:'old', status:'outcome_unknown', error:'任务 old 的执行结果尚未确认。'}
      : {job_id:'old', status:'completed', result:{total:3}})
  })
  await assert.rejects(runEvaluation(settings, null, {interval:0}), /任务 old.*再次计费/)
  assert.equal(posts.length, 1)
  assert.equal(JSON.parse([...session.data.values()][0]).jobId, 'old')
  const options = {interval:0, replaceUnknownJobId:replace ? 'old' : undefined}
  assert.deepEqual(await runEvaluation(settings, null, options), {total:replace ? 1 : 3})
  assert.equal(posts.length, replace ? 2 : 1)
  if (replace) assert.notEqual(posts[0], posts[1])
})

test('a dropped evaluation receipt survives reload with one key and independent credentials or payloads', async t => {
  const session = storage(), accepted = new Map(), posts = []
  replaceGlobal(t, 'sessionStorage', session)
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    const key = options.headers.get('Idempotency-Key')
    assert.match(key, /^[a-f0-9-]{36}$/)
    if (!accepted.has(key)) accepted.set(key, 'job-' + accepted.size)
    posts.push(key)
    if (posts.length === 1) throw new TypeError('accepted then disconnected')
    return json({job_id: accepted.get(key), status: 'completed', result: {total: 1}})
  })
  const body = {dialog_cases: [{question: 'private question', expected_intent: 'a'}]}
  await assert.rejects(runEvaluation(settings, body), /提交结果未知/)
  const stored = JSON.stringify([...session.data])
  assert.ok(!stored.includes(settings.pythonToken) && !stored.includes('private question'))
  const refreshed = await import('../src/lib/api.js?evaluation-after-refresh')
  await refreshed.runEvaluation({...settings, pythonToken:'different'}, body)
  await refreshed.runEvaluation(settings, {dialog_cases: [{question:'different'}]})
  await refreshed.runEvaluation(settings, {dialog_cases:[{expected_intent:'a', question:'private question'}]})
  assert.equal(posts[3], posts[0])
  assert.equal(new Set(posts.slice(0, 3)).size, 3)
  assert.equal(accepted.size, 3)
  await refreshed.runEvaluation(settings, body)
  assert.notEqual(posts[4], posts[0])
})

test('an unknown evaluation older than the server window needs a separate explicit new run', async t => {
  const session = storage(), posts = []
  replaceGlobal(t, 'sessionStorage', session)
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    posts.push(options.headers.get('Idempotency-Key'))
    if (posts.length === 1) throw new TypeError('no response')
    return json({job_id:'new', status:'completed', result:{total:1}})
  })
  await assert.rejects(runEvaluation(settings), /提交结果未知/)
  const [key, value] = [...session.data][0]
  session.setItem(key, JSON.stringify({...JSON.parse(value), createdAt:Date.now()-24*60*60*1000}))
  await assert.rejects(runEvaluation(settings), /已超过 24 小时/)
  assert.equal(posts.length, 1)
  await runEvaluation(settings)
  assert.notEqual(posts[0], posts[1])
})

for (const [status, hint] of [[409, /内容不符/], [410, /已过期/]]) {
  test(`evaluation ${status} reports the unresolved outcome before any new submission`, async t => {
    const session = storage(), posts = []
    replaceGlobal(t, 'sessionStorage', session)
    t.mock.method(globalThis, 'fetch', async (_, options) => {
      posts.push(options.headers.get('Idempotency-Key'))
      return posts.length === 1 ? json({}, status) : json({job_id:'new', status:'completed', result:{total:1}})
    })
    await assert.rejects(runEvaluation(settings), hint)
    assert.equal(posts.length, 1)
    await runEvaluation(settings)
    assert.notEqual(posts[1], posts[0])
  })
}

test('an old evaluation binding without credential ownership cannot expose or duplicate its job', async t => {
  const session = storage()
  replaceGlobal(t, 'sessionStorage', session)
  session.setItem('zhiying.eval:python:/api/zhiying:u-test', 'old-job')
  t.mock.method(globalThis, 'fetch', () => assert.fail('unexpected network request'))
  await assert.rejects(runEvaluation(settings), /旧版任务.*访问令牌/)
})

test('plain HTTP supports private recovery keys and UUIDs compatible with secure contexts', async t => {
  const session = storage(), nativeCrypto = crypto, message = '客户的未公开订单说明'
  replaceGlobal(t, 'sessionStorage', session)
  replaceGlobal(t, 'crypto', {getRandomValues: nativeCrypto.getRandomValues.bind(nativeCrypto)})
  const uuidV4 = /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/
  assert.match(newRequestId(), uuidV4)
  const posts = []
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    posts.push(options.headers.get('Idempotency-Key') || JSON.parse(options.body).client_request_id)
    throw new Error('connection lost')
  })
  await assert.rejects(requestChat(settings, message), /connection lost/)
  await assert.rejects(runEvaluation(settings, {dialog_cases:[{question:message}]}), /提交结果未知/)
  assert.ok(posts.every(id => uuidV4.test(id)))
  const stored = JSON.stringify([...session.data])
  assert.ok(!stored.includes(message) && !stored.includes(settings.pythonToken))
  Object.defineProperty(globalThis, 'crypto', {value:nativeCrypto, configurable:true})
  const refreshed = await import('../src/lib/api.js?plain-http-refresh')
  assert.equal(await refreshed.recoverableChatId(settings, message), posts[0])
  await assert.rejects(refreshed.runEvaluation(settings, {dialog_cases:[{question:message}]}), /提交结果未知/)
  assert.equal(posts[1], posts[2])
})

test('search execution failure is rejected even when HTTP succeeds', async t => {
  t.mock.method(globalThis, 'fetch', async () => json({ success: false, results: [], cached: false, reranked: false }))
  await assert.rejects(requestSearch(settings, 'failed search'), /检索.*失败/)
})

test('a successful search with no matching documents stays a valid empty result', async t => {
  t.mock.method(globalThis, 'fetch', async () => json({ success: true, results: [], cached: false, reranked: false }))
  const result = await requestSearch(settings, 'empty search')
  assert.equal(result.success, true)
  assert.deepEqual(result.results, [])
})
