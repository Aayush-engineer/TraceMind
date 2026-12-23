export interface TraceMindConfig {
  /** Defaults to the TRACEMIND_API_KEY environment variable. */
  apiKey?:              string
  /** Optional. The API key decides the project; if you set a name it must match that project. Defaults to TRACEMIND_PROJECT. */
  project?:             string
  /** Defaults to TRACEMIND_BASE_URL, then http://localhost:8000. */
  baseUrl?:             string
  batchSize?:           number
  /** Most spans kept in memory while the server is unreachable (oldest dropped first). Default 1000. */
  maxBuffer?:           number
  /** Also flush on SIGTERM/SIGINT (off by default: adding signal handlers changes how your app exits). */
  flushOnSignals?:      boolean
  flushIntervalMs?:     number
  timeoutMs?:           number
  debug?:               boolean
  redactPii?:           boolean
  maskInputs?:          boolean
  maskOutputs?:         boolean
  /**
   * Store the system prompt and chat history with each wrapOpenAI() span so `tracemind replay`
   * can ask a candidate model exactly what your app asked. Off by default (system prompts and
   * history are more sensitive than one question). Defaults to TRACEMIND_CAPTURE_MESSAGES.
   * `redactPii` applies to what is stored and `maskInputs` turns capture off.
   */
  captureMessages?:     boolean
  customRedactPatterns?: Array<[RegExp | string, string]>
}

export interface Span {
  span_id:     string
  trace_id:    string
  project:     string
  name:        string
  input:       string
  output:      string
  error?:      string
  duration_ms: number
  status:      'success' | 'error'
  /** 0-10 scores you computed yourself, e.g. { overall: 8 }. A span with a score is not auto-judged. */
  scores?:     Record<string, number>
  metadata?:   Record<string, unknown>
  tags?:       string[]
  timestamp:   number
}

export interface EvalRunResult {
  run_id:    string
  status:    'pending' | 'running' | 'completed' | 'failed'
  pass_rate: number
  avg_score: number
  passed:    number
  failed:    number
  total:     number
  results:   Array<{
    id:        string
    input:     string
    output:    string
    score:     number
    passed:    boolean
    reasoning: string
    error?:    string
  }>
}

export interface DatasetExample {
  input:      string
  expected?:  string
  criteria?:  string[]
  category?:  string
  tags?:      string[]
  difficulty?: 'easy' | 'medium' | 'hard' | 'adversarial'
}

// ─── PII Redactor ─────────────────────────────────────────────────────────────

const PII_PATTERNS: Array<[RegExp, string]> = [
  [/\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b/g,         '[EMAIL]'],
  [/\b(\+\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b/g,  '[PHONE]'],
  [/\b(?:\d{4}[-\s]?){3}\d{4}\b/g,                                   '[CARD]'],
  [/\b\d{3}-\d{2}-\d{4}\b/g,                                         '[SSN]'],
  [/\b(?:\d{1,3}\.){3}\d{1,3}\b/g,                                   '[IP]'],
  [/\b(sk-|pk-|tm_live_|Bearer\s)[A-Za-z0-9_\-]{20,}/g,             '[API_KEY]'],
  [/\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b/g,   '[JWT]'],
]

class PIIRedactor {
  private patterns: Array<[RegExp, string]>

  constructor(custom: Array<[RegExp | string, string]> = []) {
    this.patterns = [...PII_PATTERNS]
    for (const [pat, rep] of custom) {
      this.patterns.push([
        typeof pat === 'string' ? new RegExp(pat, 'g') : pat,
        rep
      ])
    }
  }

  redact(text: string): string {
    if (typeof text !== 'string') return text
    for (const [pattern, replacement] of this.patterns) {
      text = text.replace(pattern, replacement)
    }
    return text
  }
}

// ─── DatasetBuilder ───────────────────────────────────────────────────────────

export class DatasetBuilder {
  private examples: DatasetExample[] = []

  constructor(
    private readonly tm:   TraceMind,
    private readonly name: string,
  ) {}

  add(example: DatasetExample): this {
    if (!example.input?.trim()) {
      throw new Error('input cannot be empty')
    }
    this.examples.push({
      criteria:   [],
      category:   'general',
      tags:       [],
      difficulty: 'medium',
      ...example,
    })
    return this
  }

  addBatch(examples: DatasetExample[]): this {
    examples.forEach(e => this.add(e))
    return this
  }

  get size(): number { return this.examples.length }

  async push(): Promise<{ name: string; examples_added: number }> {
    if (this.examples.length === 0) {
      throw new Error('Dataset is empty. Add examples before pushing.')
    }
    const res = await this.tm['_request']('POST', '/api/datasets', {
      name:     this.name,
      project:  this.tm.project,
      examples: this.examples,
    })
    return res
  }
}

// ─── EvalRun ─────────────────────────────────────────────────────────────────

export class EvalRun {
  private data: Partial<EvalRunResult>

  constructor(data: Partial<EvalRunResult>, private readonly tm: TraceMind) {
    this.data = data
  }

  get runId():    string { return this.data.run_id ?? '' }
  get status():   string { return this.data.status  ?? 'unknown' }
  get passRate(): number { return this.data.pass_rate ?? 0 }
  get avgScore(): number { return this.data.avg_score ?? 0 }
  get total():    number { return this.data.total     ?? 0 }
  get passed():   number { return this.data.passed    ?? 0 }
  get failed():   number { return this.data.failed    ?? 0 }
  get results():  EvalRunResult['results'] { return this.data.results ?? [] }

  get failures(): EvalRunResult['results'] {
    return this.results.filter(r => !r.passed)
  }

  get isComplete(): boolean { return this.status === 'completed' }

  async wait(options: {
    pollIntervalMs?: number
    timeoutMs?:      number
    onProgress?:     (run: EvalRun) => void
  } = {}): Promise<EvalRun> {
    const { pollIntervalMs = 2000, timeoutMs = 300_000, onProgress } = options
    const start = Date.now()

    while (Date.now() - start < timeoutMs) {
      const data = await this.tm['_request']('GET', `/api/evals/${this.runId}`)
      this.data  = data

      if (onProgress) onProgress(this)

      if (this.isComplete) return this
      if (this.status === 'failed') throw new Error(`Eval ${this.runId} failed`)

      await sleep(pollIntervalMs)
    }

    throw new Error(`Eval ${this.runId} timed out after ${timeoutMs}ms`)
  }

  printSummary(): this {
    console.log(`\n${'='.repeat(48)}`)
    console.log(`Eval: ${this.runId}`)
    console.log(`Status:     ${this.status}`)
    console.log(`Pass rate:  ${(this.passRate * 100).toFixed(1)}% (${this.passed}/${this.total})`)
    console.log(`Avg score:  ${this.avgScore.toFixed(2)}/10`)
    if (this.failures.length > 0) {
      console.log('\nTop failures:')
      this.failures.slice(0, 5).forEach(f => {
        console.log(`  [${f.score.toFixed(1)}] ${f.input.slice(0, 60)}`)
        console.log(`        → ${f.reasoning.slice(0, 80)}`)
      })
    }
    console.log('='.repeat(48) + '\n')
    return this
  }

  toString(): string {
    return `EvalRun(${this.runId}, ${this.status}, ${(this.passRate*100).toFixed(0)}% pass)`
  }
}

// ─── Span Context ─────────────────────────────────────────────────────────────

export class SpanContext {
  private output:   unknown = null
  private scores:   Record<string, number> = {}
  private metadata: Record<string, unknown> = {}
  private error:    string = ''
  readonly spanId:  string
  readonly traceId: string
  private readonly t0: number

  constructor(
    private readonly tm:   TraceMind,
    private readonly name: string,
    private readonly inputData: Record<string, unknown>,
  ) {
    this.spanId  = randomId()
    this.traceId = randomId()
    this.t0      = Date.now()
  }

  setOutput(output: unknown): this {
    this.output = output
    return this
  }

  score(dimension: string, value: number): this {
    this.scores[dimension] = Math.max(0, Math.min(10, value))
    return this
  }

  setMeta(key: string, value: unknown): this {
    this.metadata[key] = value
    return this
  }

  setError(err: string): this {
    this.error = err
    return this
  }

  flush(): void {
    const duration = Date.now() - this.t0
    this.tm['_bufferSpan']({
      span_id:     this.spanId,
      trace_id:    this.traceId,
      project:     this.tm.project,
      name:        this.name,
      input:       JSON.stringify(this.inputData).slice(0, 2000),
      output:      (typeof this.output === 'string' ? this.output : safeStringify(this.output ?? '')).slice(0, 2000),
      error:       this.error,
      duration_ms: duration,
      status:      this.error ? 'error' : 'success',
      scores:      Object.keys(this.scores).length ? this.scores : undefined,
      metadata:    this.metadata,
      timestamp:   this.t0 / 1000,
    })
  }
}

// ─── Stream Span Context ──────────────────────────────────────────────────────

export class StreamSpanContext {
  private chunks:         string[] = []
  private firstTokenTime: number | null = null
  private metadata:       Record<string, unknown> = {}
  private inputText:      string = ''
  readonly spanId:        string
  readonly traceId:       string
  private readonly t0:    number

  constructor(
    private readonly tm:   TraceMind,
    private readonly name: string,
  ) {
    this.spanId  = randomId()
    this.traceId = randomId()
    this.t0      = Date.now()
  }

  setInput(text: string): this {
    this.inputText = text
    return this
  }

  addChunk(chunk: string): void {
    if (chunk && this.firstTokenTime === null) {
      this.firstTokenTime = Date.now()
    }
    if (chunk) this.chunks.push(chunk)
  }

  get output(): string { return this.chunks.join('') }
  get firstTokenLatencyMs(): number {
    return this.firstTokenTime ? this.firstTokenTime - this.t0 : 0
  }

  flush(error?: string): void {
    this.tm['_bufferSpan']({
      span_id:     this.spanId,
      trace_id:    this.traceId,
      project:     this.tm.project,
      name:        this.name,
      input:       this.inputText.slice(0, 2000),
      output:      this.output.slice(0, 2000),
      error:       error ?? '',
      duration_ms: Date.now() - this.t0,
      status:      error ? 'error' : 'success',
      metadata: {
        first_token_ms: this.firstTokenLatencyMs,
        total_chunks:   this.chunks.length,
        streaming:      true,
      },
      timestamp: this.t0 / 1000,
    })
  }
}

// ─── TraceMind Core ───────────────────────────────────────────────────────────

const SDK_VERSION = '0.4.0'
const LOCAL_URL   = 'http://localhost:8000'

function env(name: string): string | undefined {
  return typeof process !== 'undefined' ? process.env?.[name] : undefined
}

const envFlag = (name: string): boolean => ['1', 'true', 'yes', 'on'].includes((env(name) ?? '').trim().toLowerCase())

// ─── Conversation capture (opt-in, for faithful replay) ───────────────────────

const CONV_MAX_MESSAGES = 20
const CONV_MAX_MESSAGE  = 4_000
const CONV_MAX_TOTAL    = 24_000
const CONV_MAX_SYSTEM   = 6_000

/** Plain text of a message's content; `lossy` is true when something that is not text was left out. */
function contentText(content: unknown): { text: string; lossy: boolean } {
  if (content == null) return { text: '', lossy: false }
  if (typeof content === 'string') return { text: content, lossy: false }
  if (Array.isArray(content)) {
    const parts: string[] = []
    let lossy = false
    for (const b of content as any[]) {
      if (typeof b === 'string') parts.push(b)
      else if (['text', 'input_text', 'output_text'].includes(b?.type) && typeof b?.text === 'string') parts.push(b.text)
      else lossy = true
    }
    return { text: parts.join('\n'), lossy }
  }
  return { text: '', lossy: true }
}

/** What is stored under metadata.conversation, or null. Never throws. */
function buildConversation(messages: unknown, redact?: (t: string) => string):
  { v: 1; system: string; messages: Array<{ role: string; content: string }>; truncated: boolean; lossy: boolean } | null {
  try {
    if (!Array.isArray(messages)) return null
    const sys: string[] = []
    let out: Array<{ role: string; content: string }> = []
    let lossy = false
    let truncated = false
    for (const m of messages as any[]) {
      const { text, lossy: l } = contentText(m?.content)
      lossy = lossy || l
      if (m?.role === 'system' || m?.role === 'developer') { if (text.trim()) sys.push(text.trim()); continue }
      if (m?.role !== 'user' && m?.role !== 'assistant') { lossy = true; continue }   // tool results
      if (m.role === 'assistant' && Array.isArray(m.tool_calls) && m.tool_calls.length) lossy = true
      let t = text.trim()
      if (!t) continue
      if (t.length > CONV_MAX_MESSAGE) { t = t.slice(0, CONV_MAX_MESSAGE); truncated = true }
      out.push({ role: m.role, content: t })
    }
    if (out.length > CONV_MAX_MESSAGES) { out = out.slice(-CONV_MAX_MESSAGES); truncated = true }
    while (out.length > 1 && out.reduce((n, x) => n + x.content.length, 0) > CONV_MAX_TOTAL) { out.shift(); truncated = true }
    if (!out.length) return null
    let system = sys.join('\n\n')
    if (system.length > CONV_MAX_SYSTEM) { system = system.slice(0, CONV_MAX_SYSTEM); truncated = true }
    if (redact) {
      system = redact(system)
      out = out.map(x => ({ role: x.role, content: redact(x.content) }))
    }
    return { v: 1, system, messages: out, truncated, lossy }
  } catch {
    return null                                   // observability must never break the app
  }
}

export class TraceMind {
  readonly project:  string
  readonly apiKey:   string
  readonly baseUrl:  string

  private buffer:    Span[] = []
  private flushTimer: ReturnType<typeof setInterval> | null = null
  private flushing:  Promise<void> = Promise.resolve()
  private redactor:  PIIRedactor | null
  private warnedAuth = false
  private exitHandler: (() => void) | null = null
  private readonly batchSize:   number
  private readonly maxBuffer:   number
  private readonly debug:       boolean
  private readonly maskInputs:  boolean
  private readonly maskOutputs: boolean
  private readonly captureMessages: boolean

  constructor(config: TraceMindConfig = {}) {
    const apiKey = config.apiKey ?? env('TRACEMIND_API_KEY')
    if (!apiKey) {
      throw new Error(
        'TraceMind needs an API key: pass { apiKey } or set TRACEMIND_API_KEY. ' +
        'Create one with POST /api/projects or `python -m backend.demo`.')
    }

    this.apiKey      = apiKey
    this.project     = config.project ?? env('TRACEMIND_PROJECT') ?? ''
    // Nothing leaves your machine unless you point the SDK at a server.
    this.baseUrl     = (config.baseUrl ?? env('TRACEMIND_BASE_URL') ?? LOCAL_URL).replace(/\/+$/, '')
    this.batchSize   = config.batchSize      ?? 20
    this.maxBuffer   = config.maxBuffer      ?? 1000
    this.debug       = config.debug          ?? false
    this.maskInputs  = config.maskInputs     ?? false
    this.maskOutputs = config.maskOutputs    ?? false
    this.captureMessages = config.captureMessages ?? envFlag('TRACEMIND_CAPTURE_MESSAGES')
    this.redactor    = config.redactPii
      ? new PIIRedactor(config.customRedactPatterns)
      : null

    const intervalMs = config.flushIntervalMs ?? 5_000
    this.flushTimer  = setInterval(() => { void this._flush() }, intervalMs)
    // Never keep a script alive just because TraceMind is loaded.
    ;(this.flushTimer as { unref?: () => void }).unref?.()

    if (typeof process !== 'undefined' && typeof process.on === 'function') {
      // Fires when the event loop drains, so the pending flush can still finish. Only once:
      // if the server is down the flush fails, and flushing again on every beforeExit
      // would keep the process alive forever.
      this.exitHandler = () => { void this._flush() }
      process.once('beforeExit', this.exitHandler)
      if (config.flushOnSignals) {
        for (const sig of ['SIGTERM', 'SIGINT'] as const) {
          process.once(sig, () => {
            this.shutdown().finally(() => process.kill(process.pid, sig))
          })
        }
      }
    }
  }

  // ── Integration helpers ──────────────────────────────────────────────────

  /**
   * Trace every `client.chat.completions.create()` call. Works with the OpenAI SDK and
   * any client with the same shape (Groq, Together, OpenRouter, vLLM, ...): pass
   * `{ provider: 'groq' }` so costs use that provider's prices. Streaming is supported;
   * token counts then need `stream_options: { include_usage: true }`.
   */
  wrapOpenAI<T extends object>(client: T, options: { provider?: string } = {}): T {
    const tm       = this
    const provider = options.provider ?? 'openai'
    const originalChat = (client as any).chat

    const record = (p: {
      spanId: string; traceId: string; t0: number; model: string; input: string;
      output: string; usage?: any; error?: unknown; streaming?: boolean; conversation?: Record<string, unknown>
    }) => {
      const inputTokens  = Number(p.usage?.prompt_tokens     ?? 0)
      const outputTokens = Number(p.usage?.completion_tokens ?? 0)
      tm._bufferSpan({
        span_id:     p.spanId,
        trace_id:    p.traceId,
        project:     tm.project,
        name:        `${provider}/${p.model}`,
        input:       p.input.slice(0, 2000),
        output:      p.output.slice(0, 2000),
        error:       p.error ? String((p.error as any)?.message ?? p.error).slice(0, 500) : '',
        duration_ms: Date.now() - p.t0,
        status:      p.error ? 'error' : 'success',
        // snake_case names are what the server reads to compute cost
        metadata: {
          model: p.model, provider,
          input_tokens: inputTokens, output_tokens: outputTokens,
          ...(p.streaming ? { streaming: true } : {}),
          ...(p.conversation ?? {}),
        },
        tags:      [provider, p.model],
        timestamp: p.t0 / 1000,
      })
    }

    const wrappedCompletions = {
      create: async (params: any, ...rest: any[]) => {
        const t0      = Date.now()
        const spanId  = randomId()
        const traceId = randomId()
        const model   = params?.model ?? 'unknown'

        const lastUser = [...(params?.messages ?? [])].reverse()
          .find((m: any) => m.role === 'user')
        const input = typeof lastUser?.content === 'string'
          ? lastUser.content
          : safeStringify(lastUser?.content ?? '')
        const base = { spanId, traceId, t0, model, input, conversation: tm._conversationMeta(params?.messages) }

        let response: any
        try {
          response = await originalChat.completions.create(params, ...rest)
        } catch (error) {
          record({ ...base, output: '', error })
          throw error
        }

        if (!params?.stream) {
          record({ ...base, output: response?.choices?.[0]?.message?.content ?? '', usage: response?.usage })
          return response
        }

        // Streaming: pass chunks through untouched and record when the stream ends
        // (or the caller stops early).
        const chunks: string[] = []
        let usage: any
        async function* tap() {
          let error: unknown
          try {
            for await (const chunk of response) {
              const delta = chunk?.choices?.[0]?.delta?.content
              if (delta) chunks.push(delta)
              if (chunk?.usage) usage = chunk.usage
              yield chunk
            }
          } catch (e) {
            error = e
            throw e
          } finally {
            record({ ...base, output: chunks.join(''), usage, error, streaming: true })
          }
        }
        return new Proxy(response, {
          get(target, prop) {
            if (prop === Symbol.asyncIterator) return () => tap()
            const value = Reflect.get(target, prop, target)
            return typeof value === 'function' ? value.bind(target) : value
          },
        })
      },
    }

    return new Proxy(client, {
      get(target, prop) {
        if (prop === 'chat') {
          return new Proxy(originalChat, {
            get(chatTarget, chatProp) {
              if (chatProp === 'completions') return wrappedCompletions
              return (chatTarget as any)[chatProp]
            }
          })
        }
        return (target as any)[prop]
      }
    })
  }

  // ── Decorator pattern ────────────────────────────────────────────────────

  trace<TArgs extends unknown[], TReturn>(
    name: string,
    fn:   (...args: TArgs) => Promise<TReturn>,
    tags: string[] = [],
  ): (...args: TArgs) => Promise<TReturn> {
    const tm = this
    return async function (...args: TArgs): Promise<TReturn> {
      const spanId  = randomId()
      const traceId = randomId()
      const t0      = Date.now()

      // A single string argument is recorded as-is (so it can be replayed and
      // added to regression sets); anything else as JSON.
      const inputRepr = args.length === 1 && typeof args[0] === 'string'
        ? args[0]
        : safeStringify(args)

      try {
        const result   = await fn(...args)
        tm._bufferSpan({
          span_id:     spanId,
          trace_id:    traceId,
          project:     tm.project,
          name,
          input:       inputRepr.slice(0, 2000),
          output:      (typeof result === 'string' ? result : safeStringify(result)).slice(0, 2000),
          error:       '',
          duration_ms: Date.now() - t0,
          status:      'success',
          metadata:    tags.length ? { tags } : undefined,
          timestamp:   t0 / 1000,
        })
        return result
      } catch (err: any) {
        tm._bufferSpan({
          span_id:     spanId,
          trace_id:    traceId,
          project:     tm.project,
          name,
          input:       inputRepr.slice(0, 2000),
          output:      '',
          error:       String(err?.message ?? err).slice(0, 500),
          duration_ms: Date.now() - t0,
          status:      'error',
          metadata:    tags.length ? { tags } : undefined,
          timestamp:   t0 / 1000,
        })
        throw err
      }
    }
  }

  // ── Context manager ──────────────────────────────────────────────────────

  span(name: string, input: Record<string, unknown> = {}): SpanContext {
    return new SpanContext(this, name, input)
  }

  streamSpan(name: string): StreamSpanContext {
    return new StreamSpanContext(this, name)
  }

  // ── Manual log ───────────────────────────────────────────────────────────

  log(params: {
    name:      string
    input:     string
    output:    string
    score?:    number
    metadata?: Record<string, unknown>
    traceId?:  string
    tags?:     string[]
  }): void {
    this._bufferSpan({
      span_id:     randomId(),
      trace_id:    params.traceId ?? randomId(),
      project:     this.project,
      name:        params.name,
      input:       params.input.slice(0, 2000),
      output:      params.output.slice(0, 2000),
      error:       '',
      duration_ms: 0,
      status:      'success',
      // `scores` is what the server reads; a score here skips the automatic judge
      scores:      params.score != null ? { overall: Math.max(0, Math.min(10, params.score)) } : undefined,
      metadata:    { ...(params.metadata ?? {}), ...(params.tags?.length ? { tags: params.tags } : {}) },
      timestamp:   Date.now() / 1000,
    })
  }

  // ── Dataset ──────────────────────────────────────────────────────────────

  dataset(name: string): DatasetBuilder {
    return new DatasetBuilder(this, name)
  }

  // ── Eval ─────────────────────────────────────────────────────────────────

  async runEval(params: {
    datasetName:   string
    judgeCriteria?: string[]
    systemPrompt?:  string
    name?:          string
    gitCommit?:     string
  }): Promise<EvalRun> {
    const data = await this._request('POST', '/api/evals/run', {
      project:        this.project,
      dataset_name:   params.datasetName,
      judge_criteria: params.judgeCriteria ?? ['accurate', 'helpful'],
      system_prompt:  params.systemPrompt,
      name:           params.name,
      git_commit:     params.gitCommit,
    })
    return new EvalRun(data, this)
  }

  // ── Agent ─────────────────────────────────────────────────────────────────

  async ask(query: string, projectId?: string): Promise<string> {
    const projects = await this._request('GET', '/api/projects')
    const pid      = projectId ??
      (this.project
        ? projects.projects?.find((p: any) => p.name === this.project)?.id
        : projects.projects?.[0]?.id)

    if (!pid) throw new Error(this.project ? `Project '${this.project}' not found` : 'No project found for this API key')

    const run = await this._request('POST', '/api/agent/analyze', {
      project_id: pid,
      query,
    })

    // Poll for result
    const start = Date.now()
    while (Date.now() - start < 120_000) {
      const data = await this._request('GET', `/api/agent/runs/${run.run_id}`)
      if (data.status === 'completed') return data.answer ?? ''
      if (data.status === 'failed')    throw new Error(`Agent failed: ${data.error}`)
      await sleep(3000)
    }

    throw new Error('Agent timed out')
  }

  // ── Lifecycle ────────────────────────────────────────────────────────────

  /** Send everything buffered now and wait for it. Call before a serverless handler returns. */
  async flush(): Promise<void> {
    await this._flush()
  }

  /** Stop the timer and send what is left. Await this before exiting. */
  async shutdown(): Promise<void> {
    if (this.flushTimer) {
      clearInterval(this.flushTimer)
      this.flushTimer = null
    }
    if (this.exitHandler) {                       // one listener per instance would leak if you create many
      process.off('beforeExit', this.exitHandler)
      this.exitHandler = null
    }
    await this._flush()
  }

  /** Like shutdown() but fire-and-forget. */
  close(): void {
    void this.shutdown()
  }

  // ── Internal ─────────────────────────────────────────────────────────────

  /** `{ conversation }` to merge into span metadata, or {} when capture is off or inputs are masked. */
  private _conversationMeta(messages: unknown): Record<string, unknown> {
    if (!this.captureMessages || this.maskInputs) return {}
    const conv = buildConversation(messages, this.redactor ? (t: string) => this.redactor!.redact(t) : undefined)
    return conv ? { conversation: conv } : {}
  }

  private _bufferSpan(span: Span): void {
    if (this.redactor) {
      span.input  = this.redactor.redact(span.input)
      span.output = this.redactor.redact(span.output)
      if (span.error) span.error = this.redactor.redact(span.error)
    }
    if (this.maskInputs)  span.input  = '[MASKED]'
    if (this.maskOutputs) span.output = '[MASKED]'

    this.buffer.push(span)
    if (this.buffer.length > this.maxBuffer) {
      // The server is unreachable and the app keeps producing: drop the oldest, never grow without bound.
      this.buffer.splice(0, this.buffer.length - this.maxBuffer)
    }
    if (this.buffer.length >= this.batchSize) {
      void this._flush()
    }
  }

  /** Flushes run one at a time, so a retry can never overtake or duplicate a batch. */
  private _flush(): Promise<void> {
    this.flushing = this.flushing.then(() => this._send()).catch(() => {})
    return this.flushing
  }

  private async _send(): Promise<void> {
    if (this.buffer.length === 0) return

    const batch = this.buffer.splice(0, this.buffer.length)
    const url   = `${this.baseUrl}/api/traces/batch`

    try {
      const res = await fetch(url, {
        method:  'POST',
        headers: {
          'Authorization': `Bearer ${this.apiKey}`,
          'Content-Type':  'application/json',
          'X-SDK-Version': SDK_VERSION,
          'X-SDK-Lang':    'typescript',
        },
        body: JSON.stringify({ spans: batch }),
        signal: AbortSignal.timeout(10_000),
      })

      if (this.debug) {
        console.log(`[TraceMind] Flushed ${batch.length} spans — ${res.status}`)
      }
      if (res.status === 401 || res.status === 403) {
        // The most common first-run mistake: say so once, loudly, with the server's reason.
        if (!this.warnedAuth) {
          this.warnedAuth = true
          const detail = await res.text().then(t => { try { return JSON.parse(t).detail } catch { return t } }).catch(() => '')
          console.warn(`[TraceMind] ${this.baseUrl} refused the spans (HTTP ${res.status}${detail ? `: ${String(detail).slice(0, 200)}` : ''}). ` +
                       'They are being dropped. Check TRACEMIND_API_KEY, TRACEMIND_BASE_URL and, if you set one, the project name.')
        }
      } else if (res.status === 429 || res.status >= 500) {
        this._requeue(batch)             // temporary: try again on the next flush
      } else if (!res.ok && this.debug) {
        console.warn(`[TraceMind] Dropped ${batch.length} spans: HTTP ${res.status}`)
      }
    } catch (err) {
      // Never throw — observability must never crash the app. Keep the spans for the next try.
      this._requeue(batch)
      if (this.debug) {
        console.debug('[TraceMind] Flush failed (non-fatal), will retry:', err)
      }
    }
  }

  private _requeue(batch: Span[]): void {
    this.buffer.unshift(...batch)
    if (this.buffer.length > this.maxBuffer) {
      this.buffer.splice(0, this.buffer.length - this.maxBuffer)
    }
  }

  private async _request(
    method: string,
    path:   string,
    body?:  unknown,
  ): Promise<any> {
    const res = await fetch(`${this.baseUrl}${path}`, {
      method,
      headers: {
        'Authorization': `Bearer ${this.apiKey}`,
        'Content-Type':  'application/json',
      },
      body:   body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(30_000),
    })

    if (!res.ok) {
      const text = await res.text().catch(() => '')
      throw new Error(`TraceMind API error ${res.status}: ${text.slice(0, 200)}`)
    }

    return res.json()
  }
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

function randomId(): string {
  const c = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto
  if (c?.randomUUID) return c.randomUUID()
  return Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2) + Date.now().toString(36)
}

function safeStringify(value: unknown): string {
  try {
    return JSON.stringify(value) ?? String(value)
  } catch {
    return String(value)          // circular structures, BigInt, ...
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms))
}

export default TraceMind
