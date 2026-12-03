// Run against a fresh, isolated stack. The test submits one synthetic review.
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { createHash } = require('node:crypto')
const fs = require('node:fs/promises')
const path = require('node:path')
const { chromium } = require('playwright')
const { startDropProxy } = require('./drop-proxy.cjs')

function readLedger(container, order, user) {
  const query = [
    'import json, sqlite3, sys',
    "db = sqlite3.connect('file:/app/data/sandbox/business.sqlite3?mode=ro', uri=True)",
    'rows = db.execute("SELECT r.review_id, r.status FROM refund_reviews r JOIN orders o USING(order_id) WHERE r.order_id=? AND o.user_id=?", tuple(sys.argv[1:])).fetchall()',
    'print(json.dumps(dict(total=db.execute("SELECT COUNT(*) FROM refund_reviews").fetchone()[0], rows=rows)))',
  ].join('\n')
  return JSON.parse(execFileSync('docker', ['exec', container, 'python', '-c', query, order, user], { encoding: 'utf8' }))
}

async function main() {
  const [settingsFile, container, directory] = process.argv.slice(2)
  if (!directory) throw Error('Usage: node run.cjs <private-settings.json> <isolated-api-container> <new-output-directory>')
  const config = JSON.parse(settingsFile === '-' ? require('node:fs').readFileSync(0, 'utf8')
                                                : await fs.readFile(settingsFile, 'utf8'))
  const { gateway, orderId, customerToken, customerUserId, conversationId } = config
  const message = '确认提交退款核验 ' + orderId
  const stamp = () => new Date().toISOString()
  assert.ok(customerToken && customerUserId && conversationId && orderId)
  assert.match(container, /^sp-browser-[a-z0-9]+-api$/)
  await fs.mkdir(directory)
  const report = { started: stamp(), message, user: customerUserId, conv_id: conversationId, stages: [], chatPosts: [], ledger: {} }
  const snapshots = report.ledger
  const checkpoint = stage => { report.stages.push({ stage, time: stamp() }); console.log(stage) }
  const proxy = await startDropProxy(gateway)
  let browser, page
  try {
    snapshots.before = readLedger(container, orderId, customerUserId)
    assert.deepEqual(snapshots.before, {total: 0, rows: []})
    browser = await chromium.launch({ channel: 'chrome' })
    report.browser = 'Chrome ' + browser.version()
    const context = await browser.newContext({ viewport: { width: 1440, height: 940 }, locale: 'zh-CN' })
    page = await context.newPage()
    page.setDefaultTimeout(14000)
    const at = (url, tail) => new URL(url).pathname.endsWith(tail)
    const isChat = req => req.method() === 'POST' && /\/chat(?:\/stream)?$/.test(new URL(req.url()).pathname)
    page.on('request', req => { if (isChat(req)) report.chatPosts.push({ path: new URL(req.url()).pathname, ...req.postDataJSON() }) })
    const button = name => page.getByRole('button', { name, exact: true })
    const answers = page.locator('article.message.assistant:not(.message-error) .message-content > p')
    const questions = page.locator('article.message.user .message-content > p')
    const composer = page.getByRole('textbox', { name: '业务请求' })
    async function authenticate(first) {
      await button('连接配置').click()
      const dialog = page.locator('dialog[open]')
      const tokenField = dialog.getByPlaceholder('不是模型 API Key')
      assert.equal(await tokenField.inputValue(), '')
      if (first) {
        await dialog.getByPlaceholder('/api/servicepilot 或 http://localhost:8000').fill('/api/servicepilot')
        await dialog.getByPlaceholder('u1001').fill(customerUserId)
        await dialog.getByPlaceholder('留空以自动生成').fill(conversationId)
      } else {
        assert.equal(await dialog.getByPlaceholder('留空以自动生成').inputValue(), conversationId)
        assert.equal(await dialog.getByPlaceholder('u1001').inputValue(), customerUserId)
      }
      await tokenField.fill(customerToken)
      const loaded = page.waitForResponse(res => at(res.url(), '/conversation/history') && res.status() === 200)
      await button('保存配置').click()
      return (await loaded).json()
    }
    await page.goto(proxy.url)
    assert.deepEqual((await authenticate(true)).messages, [])
    await composer.fill(message)
    checkpoint('submit-once')
    await button('发送').click()
    const { receipt, payload, forwardedEvents } = await proxy.firstFinal
    assert.equal(receipt.status, 'success')
    assert.equal(receipt.conv_id, conversationId)
    assert.equal(payload.message, message)
    assert.ok(receipt.request_id && payload.client_request_id)
    const reviewId = receipt.response.match(/RFD-[A-F0-9]{32}/)?.[0]
    assert.ok(reviewId, 'Review ID absent in the original server reply')
    assert.ok(forwardedEvents.includes('stage') && !forwardedEvents.includes('final'))
    report.client_request_id = payload.client_request_id
    report.originalReceipt = receipt
    report.reviewId = reviewId
    report.progressEventsForwarded = forwardedEvents
    snapshots.committedBeforeDisconnect = readLedger(container, orderId, customerUserId)
    const expectedLedger = { total: 1, rows: [[reviewId, 'pending_manual_review']] }
    assert.deepEqual(snapshots.committedBeforeDisconnect, expectedLedger)
    assert.equal(await answers.count(), 0)
    checkpoint('server-committed-browser-has-no-final')
    const lost = page.waitForEvent('requestfailed', { predicate: isChat })
    await proxy.disconnect()
    const failed = await lost
    report.browserNetworkError = failed.failure()?.errorText
    await button('重试此请求').waitFor()
    assert.equal(await answers.count(), 0)
    assert.equal(await page.getByText(reviewId, {exact:false}).count(), 0)
    await page.screenshot({ path: path.join(directory, '01-disconnected.png') })
    checkpoint('stream-disconnected-retry-visible')

    const unauthorized = page.waitForResponse(res => at(res.url(), '/conversation/history') && [401,403].includes(res.status()))
    await page.reload()
    report.historyStatusAfterReloadWithoutToken = (await unauthorized).status()
    await button('重试恢复').waitFor()
    assert.equal(await answers.count(), 0)
    assert.equal(await page.evaluate(() => performance.getEntriesByType('navigation')[0].type), 'reload')
    checkpoint('reloaded-without-token')
    const restored = await authenticate(false)
    assert.deepEqual(restored.messages.map(m => [m.role, m.content, m.client_request_id]), [
      ['user', message, payload.client_request_id], ['assistant', receipt.response, payload.client_request_id],
    ])
    await answers.first().waitFor()
    assert.deepEqual(await answers.allTextContents(), [receipt.response])
    assert.deepEqual(await questions.allTextContents(), [message])
    assert.equal(report.chatPosts.length, 1)
    report.automaticHistory = { messages: restored.messages, displayedReply: await answers.textContent(), chatPostsSinceSubmit: 0 }
    snapshots.afterHistory = readLedger(container, orderId, customerUserId)
    assert.deepEqual(snapshots.afterHistory, expectedLedger)
    await page.screenshot({ path: path.join(directory, '02-restored.png') })
    checkpoint('same-reply-restored-by-history')

    await composer.fill(message)
    const recovery = button('恢复上次请求')
    await recovery.waitFor()
    const updatedHistory = page.waitForResponse(res => at(res.url(), '/conversation/history') && res.status() === 200)
    await recovery.click()
    const replay = await proxy.secondFinal
    assert.deepEqual(replay.receipt, receipt)
    assert.ok(replay.forwardedSteps.includes('replayed') && replay.forwardedEvents.includes('final'))
    assert.deepEqual((await (await updatedHistory).json()).messages, restored.messages)
    await page.locator('.inspector-desktop').getByText('已取回原回执', {exact: true}).waitFor()
    assert.equal(report.chatPosts.length, 2)
    assert.deepEqual(report.chatPosts[1], report.chatPosts[0])
    assert.deepEqual(await answers.allTextContents(), [receipt.response])
    assert.deepEqual(await questions.allTextContents(), [message])
    snapshots.afterExplicitRecovery = readLedger(container, orderId, customerUserId)
    assert.deepEqual(snapshots.afterExplicitRecovery, expectedLedger)
    report.explicitRecovery = { identicalFullReceipt: true, unchangedRequestPayload: true,
      serverSteps: replay.forwardedSteps,
      renderedQuestions: await questions.count(), renderedAnswers: await answers.count(),
      replySha256: createHash('sha256').update(receipt.response).digest('hex') }
    await page.screenshot({ path: path.join(directory, '03-original-receipt.png') })
    checkpoint('explicit-same-id-replay-returned-identical-full-receipt')
    report.status = 'passed'
  } catch (error) {
    report.status = 'failed'
    report.error = String(error.message).replaceAll(customerToken, '[redacted]')
    if (page) await page.screenshot({path: path.join(directory, 'diagnostic.png')}).catch(() => {})
    process.exitCode = 1
    console.error(report.error)
  } finally {
    report.finished = stamp()
    await fs.writeFile(path.join(directory, 'browser.json'), JSON.stringify(report, null, 2) + '\n')
    try { await browser?.close() } finally { await proxy.close() }
  }
}

main().catch(err => { console.error(err.name); process.exitCode = 1 })
