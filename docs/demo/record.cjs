// Run through serve.py --record so every recording starts with a fresh ledger.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { chromium } = require('playwright')

async function record() {
  const { DEMO_URL: url, DEMO_CUSTOMER: customer, DEMO_ADMIN: admin } = process.env
  if (!url || new URL(url).hostname !== '127.0.0.1' || !customer || !admin) throw Error('Use serve.py --record')
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'servicepilot-video-'))
  const size = { width: 1440, height: 900 }
  const browser = await chromium.launch(process.env.DEMO_BROWSER ? {channel: process.env.DEMO_BROWSER} : {})
  const context = await browser.newContext({viewport: size, recordVideo: {dir: directory, size}})
  const page = await context.newPage()
  const video = page.video()
  page.setDefaultTimeout(9000)
  const tools = name => page.getByRole('button', {name, exact: true})
  const chat = () => page.getByRole('textbox', {name: '业务请求'})
  async function account(user, token) {
    await tools('连接配置').click()
    await page.getByPlaceholder('u1001').fill(user)
    await page.getByPlaceholder('不是模型 API Key').fill(token)
    await tools('保存配置').click()
  }
  async function caption(message, hold) {
    // The subtitle is the only injected visual. Business data comes from the UI/API.
    await page.evaluate(value => {
      let node = document.querySelector('#recording-caption')
      if (!node) {
        node = document.createElement('div')
        node.id = 'recording-caption'
        node.style.cssText = 'position:fixed;bottom:9px;left:50%;transform:translateX(-50%);z-index:200;pointer-events:none;background:#172620f2;color:white;padding:9px 20px;border-radius:8px;font:16px/1.6 "Microsoft YaHei",sans-serif;white-space:nowrap'
        document.body.append(node)
      }
      node.textContent = value
    }, message)
    await page.waitForTimeout(hold)
  }
  const payloads = []
  let firstReceipt
  try {
    await page.goto(url)
    await account('u1001', customer)
    // Drop only delivery of the committed final frame, then let the real retry through.
    await page.route('**/chat/stream', async route => {
      payloads.push(route.request().postDataJSON())
      if (payloads.length > 2) return route.continue()
      const upstream = await route.fetch()
      const text = await upstream.text()
      const final = /event: final\r?\ndata: ([^\r\n]+)/.exec(text)
      if (!final) throw Error('Chat did not produce a final receipt')
      const receipt = JSON.parse(final[1])
      if (payloads.length === 2) {
        assert.deepEqual(receipt, firstReceipt)
        return route.fulfill({response: upstream})
      }
      firstReceipt = receipt
      assert.deepEqual(new Set(firstReceipt.agent_types), new Set(['technical', 'billing']))
      assert.ok(firstReceipt.tools_used.includes('query_sandbox_order_ledger'))
      assert.ok(firstReceipt.tools_used.includes('search_knowledge_base'))
      await route.fulfill({status: 200, contentType: 'text/event-stream', body: text.slice(0, final.index)})
    })
    await page.getByRole('button', {name:/支付争议/}).click()
    await caption('同一个问题里，客服需要分别排查登录 401 和两笔疑似重复扣款。', 3500)
    await tools('发送').click()
    await tools('重试此请求').waitFor()
    await caption('模拟断流：服务端已提交本轮，浏览器没有收到最终答复。', 3500)
    await tools('重试此请求').click()
    await page.locator('.inspector-desktop').getByText('已取回原回执').waitFor()
    assert.equal(payloads[0].client_request_id, payloads[1].client_request_id)
    const answer = page.locator('article.assistant').last()
    const answerText = await answer.innerText()
    assert.match(answerText, /401/)
    assert.match(answerText, /Token/i)
    assert.match(answerText, /199\.00 元，已入账/)
    assert.match(answerText, /199\.00 元，预授权冻结（未入账）/)
    const headers = {Authorization: 'Bearer ' + customer}
    const history = await context.request.get(url + '/api/servicepilot/conversation/history', {
      headers, params: {conv_id:firstReceipt.conv_id, user_id:'u1001'}
    })
    assert.equal(history.status(), 200)
    assert.deepEqual((await history.json()).messages.map(item => item.role), ['user', 'assistant'])
    await caption('重试沿用同一请求编号，返回原答复，会话里只保存了一问一答。', 4500)
    await caption('技术分支排查认证，账单分支查到 199 元已入账，另有 199 元预授权冻结。', 5100)
    await page.screenshot({path: path.join(__dirname, 'workbench.png')})
    await chat().fill('确认提交退款核验 ORD-20261024')
    await tools('发送').click()
    const reply = page.locator('article.assistant').filter({hasText:/RFD-[0-9A-F]{32}/}).last()
    await reply.waitFor()
    const reviewId = (await reply.innerText()).match(/RFD-[0-9A-F]{32}/)[0]
    await caption('客户确认提交后获得核验单号，可以跟踪审核进度。', 4000)
    await account('demo-reviewer', admin)
    await tools('人工复核').click()
    await tools('管理员队列').click()
    await page.getByRole('button', {name:new RegExp(reviewId)}).click()
    await page.getByRole('heading', {name:'账单流水证据'}).waitFor()
    await caption('管理员打开待审单，核对两笔流水及其入账状态。', 4300)
    await page.getByRole('combobox', {name:/复核决定/}).selectOption('approved')
    const reason = '已核对两笔流水，第二笔为预授权冻结，未发生重复入账。'
    await page.getByLabel('审核原因（客户可见）').fill(reason)
    await tools('提交复核决定').click()
    await page.getByText('核验决定已记录。').waitFor()
    await caption('管理员填写客户可见的审核原因，沙盒将决定记入这张核验单。', 3900)
    await account('u1001', customer)
    await page.getByLabel('核验单号').fill(reviewId)
    await tools('查询进度').click()
    await page.getByText('审核原因 · ' + reason).waitFor()
    await page.getByText('核验通过', {exact:true}).waitFor()
    await caption('切回原客户，按核验单号即可看到最终决定和审核原因。', 4300)
    await context.close()
    await video.saveAs(path.join(__dirname, 'servicepilot.webm'))
    console.log('Recorded both routes, ledger entries, one committed turn, admin decision and customer readback.')
  } finally {
    await context.close()
    await video.delete().catch(error => console.warn('Temporary video cleanup:', error.message))
    await browser.close()
    await fs.rmdir(directory).catch(error => console.warn('Temporary directory cleanup:', error.message))
  }
}
record().catch(error => {console.error(error); process.exitCode = 1})
