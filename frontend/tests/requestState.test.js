import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
import { createRequestState } from '../src/lib/requestState.js'
import { newRequestId, requestChat, requestHealth, requestSearch, serviceOrigin } from '../src/lib/api.js'

function state() { return { userId:'a', conversationId:'', endpoint:'/api/zhiying', pythonToken:'' } }

test('changing connection away and back invalidates old responses', () => {
  const settings = state()
  const requests = createRequestState(settings)
  const old = requests.begin('stats')
  settings.endpoint = '/other'; requests.invalidate()
  settings.endpoint = '/api/zhiying'; requests.invalidate()
  assert.equal(old.isCurrent(), false)
  assert.equal(requests.begin('stats').isCurrent(), true)
})

test('latest request wins within each slot and request settings are snapshots', () => {
  const settings = state()
  const requests = createRequestState(settings)
  const old = requests.begin('stats')
  const fresh = requests.begin('stats')
  requests.begin('monitor')
  assert.equal(old.isCurrent(), false)
  assert.equal(fresh.isCurrent(), true)
  settings.endpoint = '/changed'
  assert.equal(fresh.settings.endpoint, '/api/zhiying')
  assert.equal(fresh.isCurrent(), false)
})

const source = fs.readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8')
for (const outcome of ['success', 'failure', 'stale']) {
  test(`history restoration ${outcome} preserves conversation boundaries`, async () => {
    const settings = { ...state(), conversationId: 'c' }, requests = createRequestState(settings)
    let resolve, reject
    const context = vm.createContext({settings, requestState: requests, busy: {value:false},
      historyError:{value:''}, pendingAction:{value:''}, messages:{value:[]}, requestHistory:() => new Promise((a,b)=>{resolve=a;reject=b}),
      createMessageId:()=> 'restored', nextTick:async()=>{}, messageList:{value:null}})
    loadFunction('restoreConversation',context)
    const task = context.restoreConversation()
    assert.equal(context.busy.value,true)
    if (outcome === 'stale') { requests.invalidate(); context.messages.value=['new']; context.busy.value=true }
    if (outcome === 'failure') reject(new Error('unauthorized'))
    else resolve({messages:[{role:'assistant',content:'old'}]})
    await task
    if (outcome === 'success') {
      assert.equal(context.messages.value[0].content,'old')
      assert.equal(context.busy.value,false)
    } else if (outcome === 'failure') {
      assert.ok(context.historyError.value)
      assert.equal(context.messages.value.length,0)
    } else {
      assert.equal(context.messages.value[0],'new')
      assert.equal(context.busy.value,true)
    }
  })
}

function loadFunction(name, context) {
  const start = source.search(new RegExp(`(?:async )?function ${name}\\(`))
  const next = source.slice(start + 1).search(/\n(?:async )?function /)
  const end = next < 0 ? source.indexOf('</script>',start) : start + 1 + next
  vm.runInContext(source.slice(start,end),context)
}

test('failed restoration blocks sending into unseen context', async () => {
  const context = vm.createContext({draft:{value:'继续处理'},busy:{value:false},historyError:{value:'恢复失败'}})
  loadFunction('sendMessage',context)
  await context.sendMessage()
  assert.equal(context.draft.value,'继续处理')
})

test('a fresh conversation skips history requests', async () => {
  const settings=state(), requests=createRequestState(settings)
  const context=vm.createContext({requestState:requests,historyError:{value:'old'},requestHistory:()=>assert.fail('unexpected history read')})
  loadFunction('restoreConversation',context)
  await context.restoreConversation()
  assert.equal(context.historyError.value,'')
})

test('a knowledge mutation discards an older search result but releases its busy state', async () => {
  let finish
  const settings=state(),requests=createRequestState(settings)
  const context=vm.createContext({requestState:requests,knowledgeSearchRevision:0,searchQuery:{value:'甲'},
    busy:{value:false},searchResults:{value:[]},searched:{value:false},searchError:{value:''},
    requestSearch:()=>new Promise(r=>{finish=r}),loadStats:async()=>{},showToast:()=>{},statusText:{value:''}})
  loadFunction('searchKnowledge',context);loadFunction('knowledgeChanged',context)
  const task=context.searchKnowledge();await context.knowledgeChanged()
  finish({results:[{title:'已删除的甲'}]});await task
  assert.equal(context.searchResults.value.length,0)
  assert.equal(context.searched.value,false)
  assert.equal(context.busy.value,false)
})

for (const [name, requestName, field, result] of [
  ['loadStats','requestKnowledgeStats','knowledgeCount',{total_chunks: 99}],
  ['loadMonitor','requestMonitor','monitorData',{agent_stats:{old:true}}],
  ['loadSkills','requestSkills','skillsData',{skills:['old']}],
]) {
  for (const fail of [false,true]) {
    test(`${name}: stale ${fail ? 'error' : 'success'} cannot overwrite new connection state`, async () => {
      const settings = state()
      const requests = createRequestState(settings)
      let resolve, reject
      const pending = new Promise((a,b)=>{resolve=a;reject=b})
      const context = vm.createContext({settings,requestState:requests,[field]:{value:'new'},[requestName]:()=>pending})
      loadFunction(name,context)
      const task = context[name]()
      settings.endpoint='/other'; requests.invalidate()
      if (fail) reject(new Error('old')); else resolve(result)
      await task
      assert.equal(context[field].value,'new')
    })
  }
}

test('stale eval response does not clear a new operation busy state', async () => {
  const settings=state(), requests=createRequestState(settings)
  let resolve
  const context=vm.createContext({settings, requestState:requests, busy:{value:false},evalData:{value:'new'}, evalError:{value:''}, unknownEvalJobId:{value:''},
    statusText:{value:''}, showToast:()=>assert.fail('stale toast'), requestEvaluation:()=>new Promise(a=>{resolve=a})})
  loadFunction('runEvaluation',context)
  const task=context.runEvaluation()
  settings.endpoint='/other'; requests.invalidate(); context.busy.value=true
  resolve({avg_scores:{accuracy:0.5}})
  await task
  assert.equal(context.evalData.value,'new')
  assert.equal(context.busy.value,true)
})

test('an expired evaluation displays its new-charge warning on the evaluation page', async () => {
  const settings = state()
  const warning = '原评测任务已过期或不存在。再次点击将开始一轮新评测，可能再次计费。'
  const context = vm.createContext({requestState:createRequestState(settings), busy:{value:false},
    evalError:{value:''}, unknownEvalJobId:{value:''}, statusText:{value:''}, showToast(){},
    requestEvaluation:async()=>{throw Object.assign(new Error(warning), {status:410})}})
  loadFunction('runEvaluation', context)
  await context.runEvaluation()
  assert.equal(context.evalError.value, warning)
  assert.equal(context.busy.value, false)
  assert.match(source, /<p v-if="evalError" role="alert">{{ evalError }}<\/p>/)
})

for (const outcome of ['pending', 'failed']) {
  test(`a new conversation does not replay a ${outcome} first request with the same text`, async t => {
    const settings = state(), requests = createRequestState(settings), calls = []
    let release
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      calls.push(JSON.parse(options.body))
      if (calls.length === 1) {
        if (outcome === 'failed') return new Response('{}', { status: 503 })
        await new Promise(resolve => { release = resolve })
      }
      return new Response(JSON.stringify({ conv_id: calls.at(-1).conv_id || 'old-server-conversation', response: 'ok' }))
    })
    const old = requestChat({ ...settings }, '相同的首句话')
    if (outcome === 'failed') await assert.rejects(old, /503/)
    const chatController = new AbortController()
    const context = vm.createContext({ settings, newRequestId, requestState: requests, busy: { value: true },
      chatController, failedChat: { value: { id: 'old' } },
      historyError: { value: 'old' }, messages: { value: ['old'] }, lastResponse: { value: 'old' }, lastTrace: { value: 'old' }, persist() {} })
    loadFunction('clearConversation', context)
    context.clearConversation()
    assert.equal(chatController.signal.aborted, true)
    assert.equal(context.failedChat.value, null)
    assert.ok(settings.conversationId)
    await requestChat({ ...settings }, '相同的首句话')
    assert.notEqual(calls[0].client_request_id, calls[1].client_request_id)
    assert.notEqual(calls[0].conv_id, calls[1].conv_id)
    assert.equal(context.messages.value.length, 0)
    if (release) { release(); await old }
  })
}

test('retry replaces the failed reply and keeps a single user message', async () => {
  const settings = { ...state(), conversationId: 'c' }
  let attempts = 0, nextId = 0
  const retryIds = []
  const context = vm.createContext({
    settings, requestState: createRequestState(settings), AbortController,
    busy: { value: false }, historyError: { value: '' }, draft: { value: '确认提交退款核验' },
    messages: { value: [] }, failedChat: { value: null }, chatProgress: { value: '' },
    lastResponse: { value: null }, lastTrace: { value: null }, chatController: null,
    createMessageId: () => ++nextId, nextTick: async () => {}, messageList: { value: null },
    loadToolTrace: async () => null, loadMonitor: async () => {},
    requestChat: async (_, __, { retryId }) => {
      retryIds.push(retryId)
      if (++attempts === 1) throw Object.assign(new Error('连接中断'), {clientRequestId:'first-id'})
      return { response: '待人工核验', intent: 'billing', primaryAgent: 'billing' }
    }
  })
  loadFunction('sendMessage', context)
  await context.sendMessage()
  assert.equal(context.messages.value.at(-1).error, true)
  await context.sendMessage(context.failedChat.value)
  assert.equal(context.failedChat.value, null)
  assert.deepEqual(Array.from(context.messages.value, item => item.content), ['确认提交退款核验', '待人工核验'])
  assert.deepEqual(retryIds, [undefined, 'first-id'])
})

test('composer sends identical text as a new turn and allocates a conversation before its first send', async () => {
  const settings = state(), calls = []
  let id = 0
  const context = vm.createContext({
    settings, requestState: createRequestState(settings), AbortController, newRequestId,
    persist() {}, busy:{value:false}, historyError:{value:''}, draft:{value:'查核验进度'},
    chatProgress:{value:''}, lastResponse:{value:null}, lastTrace:{value:null}, chatController:null,
    messages:{value:[]}, failedChat:{value:null}, createMessageId:()=>++id, nextTick:async()=>{},
    messageList:{value:null}, loadToolTrace:async()=>null, loadMonitor:async()=>{},
    requestChat: async (snapshot, _, {retryId}) => {
      calls.push([snapshot.conversationId, retryId])
      if (calls.length === 1) throw Object.assign(new Error('断线'), {clientRequestId:'old'})
      return {response:'已核验'}
    }
  })
  loadFunction('sendMessage', context)
  await context.sendMessage()
  context.draft.value = '查核验进度'
  await context.sendMessage()
  assert.ok(calls[0][0])
  assert.deepEqual(calls, [[settings.conversationId, undefined], [settings.conversationId, undefined]])
  assert.deepEqual(Array.from(context.messages.value, m => m.role), ['user', 'assistant', 'user', 'assistant'])
})

test('a legacy history response without request IDs still deduplicates the recovered turn', async () => {
  const settings = {...state(), conversationId:'c'}, history = [
    {role:'user',content:'进度'}, {role:'assistant',content:'待复核'}
  ]
  let id = 0
  const context = vm.createContext({
    settings, requestState:createRequestState(settings), AbortController, busy:{value:false}, historyError:{value:''},
    pendingAction:{value:'chat'}, draft:{value:'进度'}, messages:{value:[...history]}, failedChat:{value:null},
    chatProgress:{value:''}, lastResponse:{value:null}, lastTrace:{value:null}, chatController:null,
    createMessageId:()=>++id, nextTick:async()=>{}, messageList:{value:null}, loadMonitor:async()=>{},
    requestChat:async (_, __, {retryId})=>{
      assert.equal(retryId,'original')
      return {response:'待复核',conversationId:'c'}
    }, requestHistory:async()=>({messages:history})
  })
  loadFunction('sendMessage',context)
  loadFunction('mergeRecoveredReceipt',context)
  loadFunction('restoreConversation',context)
  await context.sendMessage({fromStorage:true, content:'进度', clientRequestId:'original'})
  assert.deepEqual(Array.from(context.messages.value, m=>m.content), ['进度','待复核'])
  assert.equal(context.busy.value,false)
})

for (const inHistory of [false, true]) {
  test(`explicit recovery shows the original receipt once when recent history ${inHistory ? 'includes' : 'omits'} it`, async () => {
    const settings = {...state(), conversationId:'c'}
    const content = '确认提交退款核验 ORD-20261024', answer = '沙盒退款核验单 RFD-original'
    const recent = Array.from({ length: 20 }, (_, index) => ({
      role: index % 2 ? 'assistant' : 'user',
      content: `其他客户端消息 ${index}`,
      client_request_id: `later-${Math.floor(index / 2)}`
    }))
    if (inHistory) recent.splice(0, 2,
      {role:'user', content, client_request_id:'original'},
      {role:'assistant', content:answer, client_request_id:'original'})
    let id = 0
    const context = vm.createContext({
      settings, requestState:createRequestState(settings), AbortController, busy:{value:false}, historyError:{value:''},
      pendingAction:{value:'chat'}, draft:{value:content}, messages:{value:[]}, failedChat:{value:null},
      chatProgress:{value:''}, lastResponse:{value:null}, lastTrace:{value:null}, chatController:null,
      createMessageId:()=>++id, nextTick:async()=>{}, messageList:{value:null}, loadMonitor:async()=>{},
      requestChat:async (_, __, {retryId})=>{
        assert.equal(retryId, 'original')
        return {response:answer, conversationId:'c', clientRequestId:'original'}
      }, requestHistory:async()=>({messages:recent})
    })
    loadFunction('sendMessage', context)
    loadFunction('mergeRecoveredReceipt', context)
    loadFunction('restoreConversation', context)
    await context.sendMessage({fromStorage:true, content, clientRequestId:'original'})
    const replies = context.messages.value.filter(item => item.content === answer)
    assert.equal(replies.length, 1)
    assert.equal(replies[0].meta, inHistory ? '已恢复的近期消息' : '已恢复的请求回执')
    assert.equal(context.messages.value.length, inHistory ? 20 : 22)
    assert.equal(context.busy.value, false)
  })
}

test('history failure cannot duplicate a recovered receipt, even if the next history window omits it', async () => {
  const settings = {...state(), conversationId:'c'}
  const question = '查询退款核验', answer = '待复核'
  const pair = id => [{role:'user', content:question, client_request_id:id},
    {role:'assistant', content:answer, client_request_id:id}]
  let reads = 0, id = 0
  const context = vm.createContext({
    settings, requestState:createRequestState(settings), AbortController, busy:{value:false}, historyError:{value:''},
    pendingAction:{value:'chat'}, draft:{value:question}, messages:{value:[]}, failedChat:{value:null},
    chatProgress:{value:''}, lastResponse:{value:null}, lastTrace:{value:null}, chatController:null,
    createMessageId:()=>++id, nextTick:async()=>{}, messageList:{value:null}, loadMonitor:async()=>{},
    requestChat:async () => ({response:answer, conversationId:'c', clientRequestId:'original'}),
    requestHistory:async () => {
      if (++reads === 2) throw new Error('503')
      return {messages:pair(reads === 1 ? 'original' : 'later')}
    }
  })
  for (const name of ['mergeRecoveredReceipt', 'sendMessage', 'restoreConversation']) loadFunction(name, context)
  const answerIds = () => Array.from(context.messages.value).filter(item => item.role === 'assistant')
    .map(item => item.clientRequestId)
  await context.restoreConversation()
  await context.sendMessage({fromStorage:true, content:question, clientRequestId:'original'})
  assert.ok(context.historyError.value)
  assert.deepEqual(answerIds(), ['original'])
  assert.equal(context.messages.value.length, 2)
  await context.restoreConversation()
  assert.deepEqual(answerIds(), ['later', 'original'])
  assert.equal(context.messages.value.length, 4)
})

for (const [field, value, nextToken, draftToken] of [
  ['endpoint', '/new', 'old-test-token'],
  ['endpoint', 'https://new.example.test/api', null],
  ['endpoint', '//new.example.test/api', null],
  ['endpoint', 'https://new.example.test/api', 'new-test-token', 'new-test-token'],
  ['userId', 'new', 'old-test-token'],
  ['pythonToken', 'new', 'new'],
  ['conversationId', 'new', 'old-test-token']
]) {
  test(`saving ${field}=${value}${draftToken ? ' with a new token' : ''} applies connection isolation to the automatic health check`, async t => {
    const settings = {...state(), conversationId:'conv', pythonToken:'old-test-token'}
    const requests = []
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      requests.push([url, options.headers.get('Authorization')])
      return new Response(JSON.stringify({status:'ok'}))
    })
    let refresh
    const context = vm.createContext({
      settings, connectionDraft:{...settings, pythonToken:draftToken ?? settings.pythonToken, [field]:value},
      serviceOrigin, requestHealth,
      currentApiUrl:{value:settings.endpoint}, requestState:createRequestState(settings), chatController:null,
      connectionDialog:{value:{close(){}}}, persist(){}, restoreConversation(){},
      refreshConsole(){ refresh = context.checkHealth() }, showToast(){}
    })
    const drafts = ['draft','searchQuery','docTitle','docContent']
    for (const name of [...drafts,'knowledgeManageAccess','failedChat','busy','messages','lastResponse','lastTrace',
      'searchResults','searched','searchError','evalData','evalError','unknownEvalJobId','monitorData','skillsData','knowledgeCount',
      'healthOk','healthLabel','statusText']) context[name] = {value:'原用户尚未发送的内容'}
    loadFunction('saveConnection',context)
    loadFunction('checkHealth',context)
    context.saveConnection()
    await refresh
    assert.equal(settings.pythonToken, nextToken ?? '')
    assert.deepEqual(requests, [[`${settings.endpoint}/health`, nextToken && `Bearer ${nextToken}`]])
    for (const name of drafts) {
      assert.equal(context[name].value, field === 'conversationId' ? '原用户尚未发送的内容' : '')
    }
  })
}

test('the reply unlocks before diagnostics finish and a late trace cannot replace the next reply', async () => {
  const settings = {...state(), conversationId: 'c'}
  let id = 0
  const traces = [], monitors = []
  const context = vm.createContext({
    settings, requestState: createRequestState(settings), AbortController,
    busy: {value:false}, historyError: {value:''}, draft: {value:'first'}, messages: {value:[]},
    failedChat: {value:null}, chatProgress: {value:''}, lastResponse: {value:null}, lastTrace: {value:null},
    chatController: null, createMessageId: () => ++id, nextTick: async () => {}, messageList: {value:null},
    requestChat: async (_, text) => ({response:text, requestId:text}),
    loadToolTrace: () => new Promise(done => traces.push(done)), loadMonitor: () => new Promise(done => monitors.push(done))
  })
  loadFunction('sendMessage', context)
  await context.sendMessage()
  assert.equal(context.busy.value, false)
  assert.equal(context.messages.value.at(-1).content, 'first')
  context.draft.value = 'second'
  await context.sendMessage()
  traces[1]({trace: {id:'second'}})
  traces[0]({trace: {id:'first'}})
  monitors.forEach(done => done())
  await Promise.resolve()
  assert.equal(context.lastTrace.value.trace.id, 'second')
  assert.equal(context.messages.value.at(-1).trace.id, 'second')
})

test('a failed search renders an error rather than a successful empty search', async t => {
  const settings = state(), requests = createRequestState(settings), toasts = []
  t.mock.method(globalThis, 'fetch', async () => new Response(JSON.stringify({ success: false, results: [] })))
  const context = vm.createContext({ settings, requestState: requests, requestSearch, knowledgeSearchRevision: 0,
    searchQuery: { value: '查询' }, busy: { value: false }, searchResults: { value: ['old'] },
    searched: { value: true }, searchError: { value: '' }, statusText: { value: '' }, showToast: value => toasts.push(value) })
  loadFunction('searchKnowledge', context)
  await context.searchKnowledge()
  assert.equal(context.searched.value, false)
  assert.equal(context.searchResults.value.length, 0)
  assert.match(context.searchError.value, /失败/)
  assert.ok(toasts.every(value => !value.includes('检索完成')))
})
