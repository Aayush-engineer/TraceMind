// Runs against the compiled package and a real local HTTP server (no mocks of fetch).
import test from 'node:test'
import assert from 'node:assert/strict'
import http from 'node:http'
import { spawn, spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

import TraceMind from '../dist/esm/index.js'

const here = path.dirname(fileURLToPath(import.meta.url))
const require = createRequire(import.meta.url)

/** A tiny stand-in for POST /api/traces/batch. `plan` is a list of status codes to answer with. */
async function server(plan = []) {
  const received = []
  const srv = http.createServer((req, res) => {
    let body = ''
    req.on('data', c => (body += c))
    req.on('end', () => {
      const status = plan.length ? plan.shift() : 202
      received.push({ status, auth: req.headers.authorization, path: req.url, lang: req.headers['x-sdk-lang'],
                      spans: body ? JSON.parse(body).spans : [] })
      res.writeHead(status, { 'content-type': 'application/json' })
      res.end('{}')
    })
  })
  await new Promise(r => srv.listen(0, '127.0.0.1', r))
  const url = `http://127.0.0.1:${srv.address().port}`
  return { url, received, close: () => new Promise(r => srv.close(r)) }
}
const delivered = s => s.received.filter(r => r.status < 400).flatMap(r => r.spans)

test('a missing API key explains how to fix it', () => {
  const saved = process.env.TRACEMIND_API_KEY
  delete process.env.TRACEMIND_API_KEY
  try { assert.throws(() => new TraceMind(), /TRACEMIND_API_KEY/) } finally { if (saved) process.env.TRACEMIND_API_KEY = saved }
})

test('defaults to a local server, never a hosted one', () => {
  const saved = process.env.TRACEMIND_BASE_URL
  delete process.env.TRACEMIND_BASE_URL
  const tm = new TraceMind({ apiKey: 'k' })
  assert.equal(tm.baseUrl, 'http://localhost:8000')
  tm.close()
  if (saved) process.env.TRACEMIND_BASE_URL = saved
})

test('config falls back to environment variables', () => {
  process.env.TRACEMIND_API_KEY = 'ef_live_env'
  process.env.TRACEMIND_BASE_URL = 'https://tm.example.com/'
  process.env.TRACEMIND_PROJECT = 'envproj'
  const tm = new TraceMind()
  assert.deepEqual([tm.apiKey, tm.baseUrl, tm.project], ['ef_live_env', 'https://tm.example.com', 'envproj'])
  tm.close()
  for (const k of ['TRACEMIND_API_KEY', 'TRACEMIND_BASE_URL', 'TRACEMIND_PROJECT']) delete process.env[k]
})

test('log() sends the score where the server reads it', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'ef_live_x', baseUrl: s.url })
  tm.log({ name: 'qa', input: 'q', output: 'a', score: 8.5, tags: ['t'] })
  tm.log({ name: 'qa', input: 'q2', output: 'a2' })
  await tm.shutdown()
  const [a, b] = delivered(s)
  assert.deepEqual(a.scores, { overall: 8.5 })
  assert.equal(b.scores, undefined)                      // unscored spans get the automatic judge
  assert.equal(s.received[0].auth, 'Bearer ef_live_x')
  assert.equal(s.received[0].path, '/api/traces/batch')
  assert.equal(s.received[0].lang, 'typescript')
  await s.close()
})

test('span().score() goes to top-level scores, not metadata', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  tm.span('step', { q: 1 }).setOutput({ answer: 42 }).score('accuracy', 9).score('tone', 99).flush()
  await tm.shutdown()
  const [sp] = delivered(s)
  assert.deepEqual(sp.scores, { accuracy: 9, tone: 10 })   // clamped to 0-10
  assert.equal(sp.output, '{"answer":42}')                 // not "[object Object]"
  await s.close()
})

test('trace() records strings as-is, objects as JSON, and errors', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  const ok = tm.trace('qa', async q => ({ answer: q.toUpperCase() }))
  assert.deepEqual(await ok('hi'), { answer: 'HI' })
  const bad = tm.trace('boom', async () => { throw new Error('nope') })
  await assert.rejects(bad({ a: 1 }), /nope/)
  await tm.shutdown()
  const spans = delivered(s)
  const a = spans.find(x => x.name === 'qa'), b = spans.find(x => x.name === 'boom')
  assert.equal(a.input, 'hi'); assert.equal(a.output, '{"answer":"HI"}'); assert.equal(a.status, 'success')
  assert.equal(b.status, 'error'); assert.equal(b.error, 'nope'); assert.equal(b.input, '[{"a":1}]')
  await s.close()
})

test('spans survive a server outage and are delivered exactly once', async () => {
  const s = await server([500, 503, 202])
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  tm.log({ name: 'n', input: 'i', output: 'o' })
  await tm.flush()          // 500: kept
  await tm.flush()          // 503: kept
  await tm.flush()          // 202: delivered
  await tm.flush()          // nothing left to send
  assert.equal(s.received.length, 3)
  assert.equal(delivered(s).length, 1)
  await s.close()
})

test('network errors keep spans too', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: 'http://127.0.0.1:9' })   // nothing listens here
  tm.log({ name: 'n', input: 'i', output: 'o' })
  await tm.flush()
  assert.equal(tm.buffer.length, 1)
  Object.defineProperty(tm, 'baseUrl', { value: s.url })                     // the server comes back
  await tm.flush()
  assert.equal(delivered(s).length, 1)
  await s.close()
})

test('a rejected API key warns once and drops the spans instead of retrying forever', async () => {
  const s = await server([401, 401, 401])
  const warnings = []
  const orig = console.warn
  console.warn = (...a) => warnings.push(a.join(' '))
  try {
    const tm = new TraceMind({ apiKey: 'wrong', baseUrl: s.url })
    for (let i = 0; i < 3; i++) { tm.log({ name: 'n', input: 'i', output: 'o' }); await tm.flush() }
    assert.equal(warnings.length, 1)
    assert.match(warnings[0], /refused the spans \(HTTP 401/)
    assert.equal(tm.buffer.length, 0)
  } finally { console.warn = orig }
  await s.close()
})

test('the buffer is bounded while the server is down', async () => {
  const tm = new TraceMind({ apiKey: 'k', baseUrl: 'http://127.0.0.1:9', maxBuffer: 5, batchSize: 1000 })
  for (let i = 0; i < 20; i++) tm.log({ name: 'n', input: `i${i}`, output: 'o' })
  assert.equal(tm.buffer.length, 5)
  assert.equal(tm.buffer[4].input, 'i19')           // newest kept
  tm.close()
})

test('PII redaction and masking apply before sending', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url, redactPii: true })
  tm.log({ name: 'n', input: 'mail me at jane@example.com', output: 'ok' })
  await tm.shutdown()
  assert.equal(delivered(s)[0].input, 'mail me at [EMAIL]')
  await s.close()
})

// ── wrapOpenAI ───────────────────────────────────────────────────────────────

function fakeClient({ stream = false, fail = false } = {}) {
  const calls = []
  return {
    calls,
    apiKey: 'sk-test',
    chat: { completions: { create: async (params) => {
      calls.push(params)
      if (fail) throw new Error('rate limited')
      if (!params.stream) {
        return { choices: [{ message: { content: 'Paris.' } }], usage: { prompt_tokens: 12, completion_tokens: 3 } }
      }
      return {
        controller: 'ctl',
        helper() { return this.controller },
        async *[Symbol.asyncIterator]() {
          yield { choices: [{ delta: { content: 'Par' } }] }
          yield { choices: [{ delta: { content: 'is' } }] }
          yield { choices: [], usage: { prompt_tokens: 12, completion_tokens: 2 } }
        },
      }
    } } },
  }
}

test('wrapOpenAI records output, tokens and provider with the names the server reads', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  const client = tm.wrapOpenAI(fakeClient(), { provider: 'groq' })
  const res = await client.chat.completions.create({ model: 'openai/gpt-oss-20b',
    messages: [{ role: 'system', content: 's' }, { role: 'user', content: 'Capital of France?' }] })
  assert.equal(res.choices[0].message.content, 'Paris.')
  assert.equal(client.apiKey, 'sk-test')                 // other properties pass through
  await tm.shutdown()
  const [sp] = delivered(s)
  assert.equal(sp.name, 'groq/openai/gpt-oss-20b')
  assert.equal(sp.input, 'Capital of France?'); assert.equal(sp.output, 'Paris.')
  assert.deepEqual([sp.metadata.input_tokens, sp.metadata.output_tokens, sp.metadata.provider, sp.metadata.model],
                   [12, 3, 'groq', 'openai/gpt-oss-20b'])
  await s.close()
})

test('wrapOpenAI streaming passes chunks through and records the full text', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  const client = tm.wrapOpenAI(fakeClient())
  const stream = await client.chat.completions.create({ model: 'gpt-4o-mini', stream: true,
    messages: [{ role: 'user', content: 'Capital?' }] })
  assert.equal(stream.helper(), 'ctl')                    // stream helpers still work
  let text = ''
  for await (const chunk of stream) text += chunk.choices[0]?.delta?.content ?? ''
  assert.equal(text, 'Paris')
  await tm.shutdown()
  const [sp] = delivered(s)
  assert.equal(sp.output, 'Paris'); assert.equal(sp.metadata.streaming, true)
  assert.equal(sp.metadata.input_tokens, 12)
  await s.close()
})

test('wrapOpenAI records partial output when the caller stops early, and errors', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  const client = tm.wrapOpenAI(fakeClient())
  const stream = await client.chat.completions.create({ model: 'm', stream: true, messages: [{ role: 'user', content: 'q' }] })
  for await (const chunk of stream) { if (chunk.choices[0]?.delta?.content) break }
  const failing = tm.wrapOpenAI(fakeClient({ fail: true }))
  await assert.rejects(failing.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'q2' }] }), /rate limited/)
  await tm.shutdown()
  const spans = delivered(s)
  assert.equal(spans.find(x => x.input === 'q').output, 'Par')
  const e = spans.find(x => x.input === 'q2')
  assert.equal(e.status, 'error'); assert.match(e.error, /rate limited/)
  await s.close()
})

// ── packaging and process behaviour ──────────────────────────────────────────

// ── conversation capture (opt-in) ────────────────────────────────────────────

const CONVO = [{ role: 'system', content: 'You are the store bot.' },
               { role: 'user', content: 'Do you ship to India?' }, { role: 'assistant', content: 'Yes.' },
               { role: 'user', content: 'How long does it take?' }]

test('conversation capture is off by default', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
  await tm.wrapOpenAI(fakeClient()).chat.completions.create({ model: 'm', messages: CONVO })
  await tm.shutdown()
  const [sp] = delivered(s)
  assert.equal(sp.metadata.conversation, undefined)
  assert.equal(sp.input, 'How long does it take?')
  await s.close()
})

test('captureMessages stores system prompt and history, on success, errors and streams, without touching the request', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url, captureMessages: true })
  const fake = fakeClient()
  const before = JSON.parse(JSON.stringify(CONVO))
  await tm.wrapOpenAI(fake).chat.completions.create({ model: 'm', messages: CONVO })
  assert.deepEqual(fake.calls[0].messages, before)                       // the app's request is unchanged
  const stream = await tm.wrapOpenAI(fakeClient()).chat.completions.create({ model: 'm', messages: CONVO, stream: true })
  for await (const _ of stream) { /* drain */ }
  await assert.rejects(tm.wrapOpenAI(fakeClient({ fail: true })).chat.completions.create({ model: 'm', messages: CONVO }))
  await tm.shutdown()
  const spans = delivered(s)
  assert.equal(spans.length, 3)
  for (const sp of spans) {
    assert.equal(sp.metadata.conversation.system, 'You are the store bot.')
    assert.deepEqual(sp.metadata.conversation.messages.map(m => m.role), ['user', 'assistant', 'user'])
    assert.equal(sp.metadata.conversation.lossy, false)
  }
  await s.close()
})

test('capture flags tool calls and images as lossy, and is bounded', async () => {
  const s = await server()
  const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url, captureMessages: true })
  const msgs = [{ role: 'user', content: [{ type: 'text', text: 'what is this' }, { type: 'image_url', image_url: { url: 'x' } }] },
                { role: 'assistant', content: null, tool_calls: [{ id: '1' }] }, { role: 'tool', content: '42' },
                ...Array.from({ length: 60 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', content: 'x'.repeat(9000) }))]
  await tm.wrapOpenAI(fakeClient()).chat.completions.create({ model: 'm', messages: msgs })
  await tm.shutdown()
  const c = delivered(s)[0].metadata.conversation
  assert.equal(c.lossy, true); assert.equal(c.truncated, true)
  assert.ok(c.messages.length <= 20 && c.messages.reduce((n, m) => n + m.content.length, 0) <= 24000)
  await s.close()
})

test('capture honours redactPii and is disabled by maskInputs; the env var turns it on', async () => {
  const s = await server()
  const red = new TraceMind({ apiKey: 'k', baseUrl: s.url, captureMessages: true, redactPii: true })
  await red.wrapOpenAI(fakeClient()).chat.completions.create({ model: 'm', messages: [
    { role: 'system', content: 'Escalate to ops@example.com' }, { role: 'user', content: 'I am jane@example.com' }] })
  await red.shutdown()
  const c = delivered(s)[0].metadata.conversation
  assert.ok(!c.system.includes('example.com') && !c.messages[0].content.includes('example.com'))

  const s2 = await server()
  const masked = new TraceMind({ apiKey: 'k', baseUrl: s2.url, captureMessages: true, maskInputs: true })
  await masked.wrapOpenAI(fakeClient()).chat.completions.create({ model: 'm', messages: CONVO })
  await masked.shutdown()
  assert.equal(delivered(s2)[0].metadata.conversation, undefined)

  process.env.TRACEMIND_CAPTURE_MESSAGES = 'true'
  try {
    const s3 = await server()
    const viaEnv = new TraceMind({ apiKey: 'k', baseUrl: s3.url })
    await viaEnv.wrapOpenAI(fakeClient()).chat.completions.create({ model: 'm', messages: CONVO })
    await viaEnv.shutdown()
    assert.ok(delivered(s3)[0].metadata.conversation)
    await s3.close()
  } finally { delete process.env.TRACEMIND_CAPTURE_MESSAGES }
  await s.close(); await s2.close()
})

test('works from both require() and import on this Node', () => {
  const cjs = require('../dist/cjs/index.js')
  assert.equal(typeof cjs.TraceMind, 'function')
  assert.equal(typeof cjs.default, 'function')
  assert.equal(typeof TraceMind, 'function')
  const viaName = spawnSync(process.execPath, ['-e',
    "const {TraceMind}=require('tracemind-sdk');const t=new TraceMind({apiKey:'k'});console.log('ok');t.close()"],
    { cwd: path.join(here, '..'), encoding: 'utf8' })
  assert.equal(viaName.stdout.trim(), 'ok', viaName.stderr)       // resolves through the package "exports" map
})

/** Run a script in a child process WITHOUT blocking this process (our test server lives here). */
function runNode(code, timeoutMs = 15000) {
  return new Promise(resolve => {
    const child = spawn(process.execPath, ['--input-type=module', '-e', code], { cwd: path.join(here, '..') })
    let stderr = ''
    child.stderr.on('data', d => (stderr += d))
    const timer = setTimeout(() => { child.kill('SIGKILL'); resolve({ status: null, stderr }) }, timeoutMs)
    child.on('exit', status => { clearTimeout(timer); resolve({ status, stderr }) })
  })
}

test('a script that never calls close() still exits, and sends its spans', async () => {
  const s = await server()
  const t0 = Date.now()
  const r = await runNode(`
    import TraceMind from 'tracemind-sdk'
    const tm = new TraceMind({ apiKey: 'k', baseUrl: '${s.url}' })
    tm.log({ name: 'script', input: 'hello', output: 'world' })
  `)
  assert.equal(r.status, 0, r.stderr || 'process did not exit (timed out)')
  assert.ok(Date.now() - t0 < 10000, 'process hung instead of exiting')
  assert.equal(delivered(s).length, 1)
  assert.equal(delivered(s)[0].name, 'script')
  await s.close()
})

test('a script exits even when the server is down and spans are still buffered', () => {
  const code = `
    import TraceMind from 'tracemind-sdk'
    const tm = new TraceMind({ apiKey: 'k', baseUrl: 'http://127.0.0.1:9' })
    tm.log({ name: 'script', input: 'hello', output: 'world' })
  `
  const t0 = Date.now()
  const r = spawnSync(process.execPath, ['--input-type=module', '-e', code],
    { cwd: path.join(here, '..'), encoding: 'utf8', timeout: 20000 })
  assert.equal(r.status, 0, r.stderr || 'process did not exit (timed out)')
  assert.ok(Date.now() - t0 < 15000)
})

test('the project name is optional and the server detail is shown when it is wrong', async () => {
  const s = await server([202, 403])
  const warnings = []
  const orig = console.warn
  console.warn = (...a) => warnings.push(a.join(' '))
  try {
    const tm = new TraceMind({ apiKey: 'k', baseUrl: s.url })
    assert.equal(tm.project, '')
    tm.log({ name: 'n', input: 'i', output: 'o' })
    await tm.flush()
    assert.equal(s.received[0].spans[0].project, '')            // server files it under the key's project
    const named = new TraceMind({ apiKey: 'k', baseUrl: s.url, project: 'other' })
    named.log({ name: 'n', input: 'i', output: 'o' })
    await named.flush()
    assert.equal(warnings.length, 1)
    assert.match(warnings[0], /HTTP 403/)
  } finally { console.warn = orig }
  await s.close()
})
