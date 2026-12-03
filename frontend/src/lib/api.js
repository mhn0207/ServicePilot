import { pollEvaluation } from './evaluationJobs.js'
const DEFAULT_API_URL = runtimeConfig().servicepilotApiUrl || runtimeConfig().zhiyingApiUrl || import.meta.env?.VITE_PYTHON_API_URL || '/api/servicepilot'
const SETTINGS_KEY = 'servicepilot.frontend.settings'
const LEGACY_SETTINGS_KEY = 'zhiying.frontend.settings'
const TAB_SETTINGS_KEY = 'servicepilot.frontend.tab'

export function createInitialSettings() {
  const saved = readSettings(true) || readSettings() || {}
  const settings = {
    pythonToken: '',
    endpoint: saved.endpoint || saved.endpoints?.python || DEFAULT_API_URL,
    userId: saved.userId || 'u1001',
    conversationId: saved.backend && saved.backend !== 'python' ? '' : saved.conversationId || ''
  }
  saveTabSettings(settings)
  return settings
}

export function saveSettings(settings) {
  const { endpoint, userId } = settings
  saveTabSettings(settings)
  try { globalThis.localStorage?.setItem(SETTINGS_KEY, JSON.stringify({ endpoint, userId })) }
  catch { /* The current tab still works with browser storage disabled. */ }
}

function saveTabSettings({ endpoint, userId, conversationId }) {
  try { globalThis.sessionStorage?.setItem(TAB_SETTINGS_KEY, JSON.stringify({ endpoint, userId, conversationId })) }
  catch { /* Session state remains usable in memory. */ }
}

export function apiBaseUrl(settings) {
  return normalizeBaseUrl(settings.endpoint || DEFAULT_API_URL)
}

export function serviceOrigin(endpoint) {
  try {
    const url = new URL(endpoint, globalThis.location?.href || 'http://localhost/')
    return ['http:', 'https:'].includes(url.protocol) ? url.origin : null
  } catch {
    return null
  }
}

export async function requestHealth(settings) {
  return requestFor(settings, '/health')
}

export async function requestHistory(settings) {
  const query = new URLSearchParams({ conv_id: settings.conversationId, user_id: settings.userId, include_request_ids: 'true' })
  return requestFor(settings, `/conversation/history?${query}`)
}

export async function requestMonitor(settings) {
  return requestFor(settings, '/monitor')
}

export async function requestSkills(settings) {
  return requestFor(settings, '/skills')
}

export async function reloadSkills(settings) {
  return requestFor(settings, '/skills/reload', { method: 'POST' })
}

export async function requestKnowledgeStats(settings) {
  return requestFor(settings, '/knowledge/stats')
}

export async function requestKnowledgeDocuments(settings) {
  return requestFor(settings, '/knowledge/documents')
}

export async function requestKnowledgeDocument(settings, documentId) {
  return requestFor(settings, `/knowledge/documents/${encodeURIComponent(documentId)}`)
}

export async function deleteKnowledgeDocument(settings, documentId, version) {
  return requestFor(settings, `/knowledge/documents/${encodeURIComponent(documentId)}?${new URLSearchParams({expected_version:version})}`, {method:'DELETE'})
}

export function requestReviewQueue(settings, status, offset, limit) {
  const query = new URLSearchParams({ status, offset: String(offset), limit: String(limit) })
  return requestFor(settings, `/admin/refund-reviews?${query}`)
}

export function requestReview(settings, id, admin = false) {
  const scope = admin ? 'admin' : 'sandbox'
  return requestFor(settings, `/${scope}/refund-reviews/${encodeURIComponent(id)}`)
}

export function decideReview(settings, id, decision, reason) {
  return requestFor(settings, `/admin/refund-reviews/${encodeURIComponent(id)}/decision`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, reason })
  })
}

export async function runEvaluation(settings, body = null, options = {}) {
  const payload = body == null ? undefined : JSON.stringify(body, (_, value) => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return value
    return Object.fromEntries(Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0))
  })
  const scope = [apiBaseUrl(settings), settings.userId, settings.pythonToken || '', payload ?? null]
  const taskKey = 'servicepilot.eval:' + await sha256(JSON.stringify(scope))
  let operation = JSON.parse(sessionStorage.getItem(taskKey) || 'null')
  if (options.replaceUnknownJobId) {
    if (!operation?.outcomeUnknown || operation.jobId !== options.replaceUnknownJobId) {
      throw new Error('原评测绑定已变化，请先查询当前任务。')
    }
    sessionStorage.removeItem(taskKey)
    operation = null
  }
  if (!operation) {
    operation = { id: newRequestId(), createdAt: Date.now() }
    // Old bindings identify a typed user name, not the account that submitted the job.
    const legacyKey = `zhiying.eval:python:${apiBaseUrl(settings)}:${settings.userId}`
    const legacyJob = !body && sessionStorage.getItem(legacyKey)
    if (legacyJob) {
      sessionStorage.removeItem(legacyKey)
      throw new Error('旧版任务未记录所属访问令牌，无法在此账号恢复。再次点击将开始一轮新评测，可能再次计费。')
    }
    sessionStorage.setItem(taskKey, JSON.stringify(operation))
  }
  function isSameOperation() {
    return JSON.parse(sessionStorage.getItem(taskKey) || 'null')?.id === operation.id
  }
  if (!operation.jobId && Date.now() - operation.createdAt >= 24 * 60 * 60 * 1000) {
    sessionStorage.removeItem(taskKey)
    throw new Error('上次提交已超过 24 小时，执行结果未知。再次点击将开始一轮新评测，可能再次计费。')
  }
  let initial = {job_id: operation.jobId, status: 'queued', completed: 0, total: 0}
  try {
    if (!operation.jobId) {
      initial = await requestFor(settings, '/eval/run', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': operation.id }, body: payload
      })
      if (!initial?.job_id) throw new Error('评测接口未返回任务 ID')
      operation.jobId = initial.job_id
      if (isSameOperation()) sessionStorage.setItem(taskKey, JSON.stringify(operation))
    }
    const result = await pollEvaluation(initial, jobId => requestFor(settings,
      `/eval/jobs/${encodeURIComponent(jobId)}`), options)
    if (result && isSameOperation()) sessionStorage.removeItem(taskKey)
    return result
  } catch (error) {
    if (error.code === 'eval_outcome_unknown') {
      operation.outcomeUnknown = true
      if (isSameOperation()) sessionStorage.setItem(taskKey, JSON.stringify(operation))
    } else if (error.status === 503 && error.code === 'eval_submission_pending') {
      delete operation.jobId
      if (isSameOperation()) sessionStorage.setItem(taskKey, JSON.stringify(operation))
      error.message = '原评测尚未确认开始。再次点击运行评测会使用原操作编号。'
    } else if (error.terminal || [404, 409, 410].includes(error.status)) {
      if (isSameOperation()) sessionStorage.removeItem(taskKey)
      if (error.status === 409) error.message = '原提交编号与评测内容不符。再次点击将开始一轮新评测，可能再次计费。'
      if ([404, 410].includes(error.status)) error.message = '原评测任务已过期或不存在。再次点击将开始一轮新评测，可能再次计费。'
    } else if (!operation.jobId && (!error.status || error.status >= 500)) {
      error.message = `提交结果未知，再次运行会使用原提交编号核对：${error.message}`
    }
    throw error
  }
}

export async function requestSearch(settings, query, topK = 5) {
  const params = new URLSearchParams({ query, top_k: String(topK) })
  const result = await requestFor(settings, `/search?${params}`, { method: 'POST' })
  if (result?.success !== true) throw new Error('知识检索执行失败，请稍后重试')
  return result
}

export async function ragTaskKey(settings) {
  const identity = await sha256(settings.pythonToken || '')
  return `zhiying.eval:rag:agent-dev-v1:${apiBaseUrl(settings)}:${settings.userId}:${identity}`
}

export async function requestRagRuns(settings, runId = '') {
  return requestFor(settings, `/eval/rag/runs${runId ? '/' + encodeURIComponent(runId) : ''}`)
}

export async function clearUnknownRagSubmission(settings) {
  const key = await ragTaskKey(settings)
  if (sessionStorage.getItem(key) === 'unknown') sessionStorage.removeItem(key)
}

export async function runRagEvaluation(settings, options = {}, resumeOnly = false) {
  const key = await ragTaskKey(settings)
  let saved = sessionStorage.getItem(key)
  if (saved === 'unknown') throw new Error('首次提交结果未知，请先刷新历史报告核对；不会自动重新提交')
  if (!saved && resumeOnly) return null
  let initial
  if (saved) initial = {job_id: saved, status: 'queued', completed: 0, total: 0}
  else {
    sessionStorage.setItem(key, 'unknown')
    try {
      initial = await requestFor(settings, '/eval/rag/run', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({suite:'agent-dev-v1'}) })
    } catch (error) {
      if (error.status && error.status < 500) sessionStorage.removeItem(key)
      else error.message = `首次提交结果未知，请核对历史报告：${error.message}`
      throw error
    }
    if (!initial?.job_id) throw new Error('提交结果未知：接口未返回任务 ID，请核对历史报告')
    sessionStorage.setItem(key, initial.job_id)
  }
  try {
    const result = await pollEvaluation(initial, id => requestFor(settings, `/eval/jobs/${encodeURIComponent(id)}`), options)
    if (result) sessionStorage.removeItem(key)
    return result
  } catch (error) {
    if (error.terminal || error.status === 404) sessionStorage.removeItem(key)
    if (error.status === 404) error.message = '任务已过期（可能服务重启）；请查看历史报告，运行中任务不能恢复'
    throw error
  }
}

async function sha256(value) {
  const bytes = new TextEncoder().encode(value)
  const digest = crypto.subtle
    ? new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))
    : (await import('@noble/hashes/sha2.js')).sha256(bytes)
  return hex(digest)
}

function hex(bytes) {
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
}

export function newRequestId() {
  if (crypto.randomUUID) return crypto.randomUUID()
  // getRandomValues also works on plain HTTP. Encode the version and variant of UUID v4.
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const id = hex(bytes)
  return [id.slice(0, 8), id.slice(8, 12), id.slice(12, 16), id.slice(16, 20), id.slice(20)].join('-')
}

function chatScope(settings) {
  return [apiBaseUrl(settings), settings.userId, settings.pythonToken || '', settings.conversationId || '']
}

async function chatAttemptKey(settings) {
  return 'servicepilot.chat.v2:' + await sha256(JSON.stringify(chatScope(settings)))
}

function readAttempt(key) {
  let attempt = chatAttempts.get(key)
  try { attempt ??= JSON.parse(globalThis.sessionStorage?.getItem(key) || 'null') }
  catch { /* The in-memory record still works with storage disabled. */ }
  return typeof attempt?.id === 'string' && attempt.expiresAt > Date.now() ? attempt : null
}

function saveAttempt(key, attempt) {
  if (attempt) chatAttempts.set(key, attempt)
  else chatAttempts.delete(key)
  try {
    if (attempt) globalThis.sessionStorage?.setItem(key, JSON.stringify(attempt))
    else globalThis.sessionStorage?.removeItem(key)
  } catch { /* Retain the record in memory when browser storage is unavailable. */ }
}

export async function recoverableChatId(settings, message) {
  if (!message) return null
  const pending = readAttempt(await chatAttemptKey(settings))
  if (pending) return pending.messageHash === await sha256(message) ? pending.id : null
  // A tab upgraded with an unfinished pre-v2 turn can explicitly recover it once.
  const legacyKey = 'servicepilot.chat:' + await sha256(JSON.stringify([...chatScope(settings), message]))
  return readAttempt(legacyKey)?.id ?? null
}

export async function requestChat(settings, message, { onStage, signal, retryId } = {}) {
  const payload = buildChatPayload(settings, message)
  const key = await chatAttemptKey(settings)
  const messageHash = await sha256(message)
  let previous = readAttempt(key)
  let legacyKey
  if (retryId && !previous) {
    legacyKey = 'servicepilot.chat:' + await sha256(JSON.stringify([...chatScope(settings), message]))
    previous = readAttempt(legacyKey)
  }
  if (retryId && (previous?.id !== retryId || (previous.messageHash && previous.messageHash !== messageHash))) {
    throw Object.assign(new Error('原请求已过期或与当前消息不符。请先核对会话记录，再决定是否重新发送。'), {
      retryable: false
    })
  }
  const attempt = {
    id: retryId || newRequestId(), messageHash,
    expiresAt: retryId ? previous.expiresAt : Date.now() + 24 * 60 * 60 * 1000
  }
  saveAttempt(key, attempt)
  if (legacyKey) saveAttempt(legacyKey, null)
  payload.client_request_id = attempt.id
  const timeout = AbortSignal.timeout(55000)
  const options = {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout
  }
  let raw, replayed = false
  try {
    raw = onStage
      ? await requestStreamingChat(settings, options, stage => {
        if (stage.step === 'replayed') replayed = true
        onStage(stage)
      })
      : await requestFor(settings, '/chat', options)
  } catch (error) {
    error.clientRequestId = attempt.id
    if ((error.retryable === false || (error.status && error.status < 500)) && readAttempt(key)?.id === attempt.id) {
      saveAttempt(key, null)
    }
    throw error
  }
  if (raw?.status !== 'failed' && readAttempt(key)?.id === attempt.id) saveAttempt(key, null)
  return { ...normalizeChatResponse(raw), clientRequestId: attempt.id, replayed }
}

async function requestStreamingChat(settings, options, onStage) {
  const response = await fetch(`${apiBaseUrl(settings)}/chat/stream`, {
    ...options,
    headers: authHeaders(settings, { ...options.headers, Accept: 'text/event-stream' })
  })
  // An older backend can reject this route before starting any turn.
  if (response.status === 404 || response.status === 405) {
    await response.body?.cancel()
    return requestFor(settings, '/chat', options)
  }
  if (!response.ok) return readJsonResponse(response)
  if (!response.body || !response.headers.get('content-type')?.startsWith('text/event-stream')) {
    throw new Error('服务没有返回聊天事件流，请重试')
  }

  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  let pending = ''
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) throw new Error('连接在最终结果返回前中断，请重试')
      pending += value
      const frames = pending.split(/\r?\n\r?\n/)
      pending = frames.pop()
      for (const frame of frames) {
        const lines = frame.split(/\r?\n/)
        const event = lines.find(line => line.startsWith('event:'))?.slice(6).trim()
        if (!['stage', 'final', 'error'].includes(event)) continue
        const data = JSON.parse(lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n'))
        if (event === 'stage') onStage(data)
        else if (event === 'final') {
          if (!data?.conv_id || !data.request_id || typeof data.response !== 'string') {
            throw new Error('聊天最终结果不完整，请重试')
          }
          return data
        } else {
          const error = new Error(data.detail || '请求处理失败')
          error.status = data.status
          error.retryable = data.retryable
          throw error
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}

export async function requestToolTrace(settings, requestId) {
  if (!requestId) return null
  const raw = await requestFor(settings, `/trace/tool/${encodeURIComponent(requestId)}`)
  return normalizeToolTraceResponse(raw)
}

export async function addKnowledge(settings, documents) {
  return requestFor(settings, '/knowledge/add', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ documents })
  })
}

export async function uploadKnowledge(settings, file) {
  const form = new FormData()
  form.append('file', file)
  return requestFor(settings, '/knowledge/upload', {
    method: 'POST',
    body: form
  })
}

function buildChatPayload(settings, message) {
  return {
    message,
    user_id: settings.userId || 'anonymous',
    conv_id: settings.conversationId || undefined
  }
}

function normalizeChatResponse(raw) {
  return {
    conversationId: raw.conv_id || '',
    requestId: raw.request_id || '',
    response: raw.response || '',
    intent: raw.intent || 'other',
    intentGroup: raw.intent_group || 'other',
    agentType: raw.agent_type || '',
    agentTypes: raw.agent_types || [],
    primaryAgent: raw.primary_agent || '',
    supportingAgents: raw.supporting_agents || [],
    routingReason: raw.routing_reason || '',
    routingConfidence: Number(raw.routing_confidence ?? 0),
    entities: raw.entities || {},
    intentConfidence: Number(raw.intent_confidence ?? 0),
    intentSourceScores: raw.intent_source_scores || {},
    escalated: Boolean(raw.escalated),
    latencyMs: Number(raw.latency_ms ?? 0),
    knowledgeUsed: Boolean(raw.knowledge_used),
    status: raw.status,
    retryable: raw.retryable,
    errorCode: raw.error_code,
    raw
  }
}

function normalizeToolTraceResponse(raw) {
  const trace = raw?.trace || {}
  return {
    requestId: raw?.request_id || '',
    found: Boolean(raw?.found),
    trace: {
      ...trace,
      toolsUsed: trace.tools_used || [],
      toolCalls: trace.tool_calls || []
    },
    raw
  }
}

const chatAttempts = new Map()
function authHeaders(settings, initial) {
  const headers = new Headers(initial)
  if (settings.pythonToken) headers.set('Authorization', `Bearer ${settings.pythonToken}`)
  return headers
}

async function requestFor(settings, path, options = {}) {
  const response = await fetch(`${apiBaseUrl(settings)}${path}`, {
    ...options,
    headers: authHeaders(settings, options.headers),
    signal: options.signal || AbortSignal.timeout(20000)
  })
  return readJsonResponse(response)
}

async function readJsonResponse(response) {
  const text = await response.text()
  let data = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = text
  }
  if (!response.ok) {
    const detail = typeof data === 'string' ? data : JSON.stringify(data)
    const error = new Error(`${response.status} ${response.statusText}: ${detail}`)
    error.status = response.status
    error.code = data?.code
    error.retryable = data?.retryable
    throw error
  }
  return data
}

function normalizeBaseUrl(value) {
  return String(value || '').replace(/\/+$/, '')
}

function readSettings(tab = false) {
  try {
    const raw = tab ? globalThis.sessionStorage?.getItem(TAB_SETTINGS_KEY)
      : globalThis.localStorage?.getItem(SETTINGS_KEY) || globalThis.localStorage?.getItem(LEGACY_SETTINGS_KEY)
    const saved = JSON.parse(raw)
    return saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : null
  } catch {
    return null
  }
}

function runtimeConfig() {
  if (typeof window === 'undefined') return {}
  return window.__SERVICEPILOT_CONFIG__ || window.__ZHIYING_CONFIG__ || {}
}
