const http = require('node:http')
const { once } = require('node:events')
const { StringDecoder } = require('node:string_decoder')

function endToEndHeaders(headers) {
  const copy = { ...headers }
  const nominated = String(headers.connection || '').toLowerCase().split(',').map(key => key.trim())
  for (const key of [...nominated, 'connection', 'keep-alive', 'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade']) {
    delete copy[key]
  }
  return copy
}

async function startDropProxy(gatewayURL) {
  const gateway = new URL(gatewayURL)
  if (gateway.protocol !== 'http:' || !['127.0.0.1', 'localhost', '[::1]'].includes(gateway.hostname)
    || gateway.pathname !== '/' || gateway.search || gateway.hash || gateway.username || gateway.password) {
    throw new Error('Expected an HTTP loopback gateway origin')
  }
  const first = Promise.withResolvers()
  const second = Promise.withResolvers()
  // The browser can fail before the test has reached its await on firstFinal.
  first.promise.catch(() => {})
  const upstreams = new Set()
  let streamCount = 0
  let heldResponse
  let heldTimer
  let retryTimer
  function startRetryWindow() {
    retryTimer ??= setTimeout(() => second.reject(new Error('Retry final timed out after 120 seconds')), 120000).unref()
  }
  second.promise.then(() => clearTimeout(retryTimer), () => clearTimeout(retryTimer))

  async function relay(req, res, capture) {
    let payload
    let body
    const headers = endToEndHeaders(req.headers)
    if (capture) {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      body = Buffer.concat(chunks)
      payload = JSON.parse(body.toString('utf8'))
      headers['accept-encoding'] = 'identity'
    }
    const upstream = http.request({
      hostname: gateway.hostname === '[::1]' ? '::1' : '127.0.0.1',
      port: gateway.port || 80, method: req.method, path: req.url, headers,
    })
    upstreams.add(upstream)
    upstream.once('close', () => upstreams.delete(upstream))
    // once(upstream, 'response') stops listening for request errors after headers.
    upstream.on('error', err => {
      capture?.reject(err)
      if (res.headersSent) res.destroy()
    })
    res.once('close', () => {
      upstream.destroy()
      if (capture === first) clearTimeout(heldTimer)
      if (!res.writableFinished) capture?.reject(new Error('Browser stream closed before completion'))
    })
    upstream.setTimeout(120000, () => upstream.destroy(new Error('Gateway timed out')))
    const responseReady = once(upstream, 'response')
    if (capture) upstream.end(body)
    else req.pipe(upstream)
    const [incoming] = await responseReady
    const responseHeaders = endToEndHeaders(incoming.headers)
    const sse = incoming.statusCode === 200 && /^text\/event-stream\b/i.test(responseHeaders['content-type'] || '')
    if (!capture || !sse) {
      capture?.reject(new Error(`Expected a successful SSE stream, received HTTP ${incoming.statusCode}`))
      res.writeHead(incoming.statusCode, responseHeaders)
      incoming.on('error', () => res.destroy())
      incoming.pipe(res)
      return
    }
    delete responseHeaders['content-length']
    res.writeHead(incoming.statusCode, responseHeaders)
    res.flushHeaders()
    const forwardedEvents = []
    const forwardedSteps = []
    const decoder = new StringDecoder('utf8')
    const forward = bytes => new Promise((resolve, reject) => res.write(bytes, err => err ? reject(err) : resolve()))
    let pending = ''
    let final
    for await (const chunk of incoming) {
      if (capture === second) await forward(chunk)
      if (final && capture === first) continue
      pending += decoder.write(chunk)
      let boundary
      while ((boundary = /\r?\n\r?\n/.exec(pending))) {
        const frame = pending.slice(0, boundary.index)
        const raw = pending.slice(0, boundary.index + boundary[0].length)
        pending = pending.slice(raw.length)
        const lines = frame.split(/\r?\n/)
        const event = lines.find(line => line.startsWith('event:'))?.slice(6).trim()
        const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        if (event === 'final') {
          final = { receipt: JSON.parse(data), payload, forwardedEvents, forwardedSteps, rawFinal: raw }
          if (capture === first) {
            heldResponse = res
            heldTimer = setTimeout(() => res.destroy(), 120000).unref()
            first.resolve(final)
            break
          }
        }
        if (capture === first) await forward(raw)
        if (event) forwardedEvents.push(event)
        if (event === 'stage') forwardedSteps.push(JSON.parse(data).step)
      }
    }
    if (!final) throw new Error('Gateway stream ended without a complete final event')
    if (capture === second) {
      await new Promise((resolve, reject) => res.end(err => err ? reject(err) : resolve()))
      second.resolve(final)
    }
  }

  const server = http.createServer((req, res) => {
    const path = req.url.split('?')[0]
    const chat = req.method === 'POST' && /\/chat\/stream\/?$/.test(path)
    const capture = chat ? [first, second][streamCount++] : undefined
    if (capture === second) startRetryWindow()
    relay(req, res, capture).catch(err => {
      capture?.reject(err)
      if (res.headersSent) res.destroy()
      else { res.writeHead(502); res.end('Local test gateway failed') }
    })
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    firstFinal: first.promise,
    secondFinal: second.promise,
    async disconnect() {
      if (!heldResponse) throw new Error('Wait for firstFinal before disconnecting')
      startRetryWindow()
      clearTimeout(heldTimer)
      const socket = heldResponse.socket
      if (socket && !socket.destroyed) {
        const closed = once(socket, 'close')
        socket.resetAndDestroy()
        await closed
      }
    },
    async close() {
      clearTimeout(heldTimer)
      first.reject(new Error('Test proxy closed before upstream final'))
      clearTimeout(retryTimer)
      second.reject(new Error('Test proxy closed before retry final'))
      const closed = new Promise((resolve, reject) => server.close(err => err ? reject(err) : resolve()))
      for (const upstream of upstreams) upstream.destroy()
      server.closeAllConnections()
      await closed
    },
  }
}

module.exports = { startDropProxy }
