# tracemind-sdk (TypeScript / Node)

Trace your LLM calls, get them scored automatically, and catch quality drops. Node 18+, works with `import` and `require`.

## 2-minute quickstart

You need a running TraceMind and an API key. From the repository root:

```bash
python -m backend.demo                      # prints a project ID and API key
uvicorn backend.main:app --port 8000        # leave running
```

Then, in another terminal (the package is not on npm yet, so build it from the repo):

```bash
cd sdk/typescript && npm install && npm run build
cd ../../examples/node-quickstart && npm install
export TRACEMIND_API_KEY=ef_live_...        # the key from the first step
node quickstart.mjs
```

Open the dashboard (`cd frontend && npm run dev`) and look at **Traces**. The judge scores them within about a minute.

## Use it in your app

```ts
import TraceMind from 'tracemind-sdk'       // CommonJS: const { TraceMind } = require('tracemind-sdk')

const tm = new TraceMind()                  // apiKey: TRACEMIND_API_KEY, baseUrl: TRACEMIND_BASE_URL (default http://localhost:8000)

// 1. Wrap an async function. A single string argument is recorded as the input.
const answer = tm.trace('support_bot', async (question: string) => agent.run(question))

// 2. Trace an OpenAI-compatible client (OpenAI, Groq, Together, vLLM ...). Streaming works.
const openai = tm.wrapOpenAI(new OpenAI())
const groq   = tm.wrapOpenAI(new OpenAI({ baseURL: 'https://api.groq.com/openai/v1', apiKey }), { provider: 'groq' })

// 3. Log something you already have. `score` (0-10) skips the automatic judge.
tm.log({ name: 'classifier', input: text, output: label, score: 9 })

// 4. Time a block of work by hand.
tm.span('retrieval', { query }).setOutput(chunks).score('relevance', 8).flush()

await tm.shutdown()                         // before exit, and before a serverless handler returns
```

Costs are computed by the server from the model, provider and token counts. For streaming responses, pass `stream_options: { include_usage: true }` to get token counts.

### Options

| Option | Default | |
|---|---|---|
| `apiKey` | `TRACEMIND_API_KEY` | required, one way or the other |
| `baseUrl` | `TRACEMIND_BASE_URL`, then `http://localhost:8000` | nothing leaves your machine unless you set a server |
| `project` | `TRACEMIND_PROJECT` | optional: the key decides the project; if set, it must match |
| `batchSize` / `flushIntervalMs` | 20 / 5000 | |
| `maxBuffer` | 1000 | spans kept in memory while the server is unreachable (oldest dropped first) |
| `redactPii`, `maskInputs`, `maskOutputs` | off | scrub emails, phones, cards, keys before sending |
| `captureMessages` | `TRACEMIND_CAPTURE_MESSAGES` (off) | with `wrapOpenAI`, also store the system prompt and recent chat history (text only, size-capped) so `tracemind replay` can reproduce your real prompt. `redactPii` applies to it and `maskInputs` turns it off |
| `flushOnSignals` | off | also flush on SIGTERM/SIGINT (changes how your app exits, so opt in) |
| `debug` | off | log every flush |

## How it behaves

- It never throws into your app and never keeps your script alive. Spans are sent in the background.
- If the server is down or busy (network error, 429, 5xx) spans are kept and retried. If the server refuses them (401/403) you get one warning with the server's reason, and they are dropped.
- Vercel AI SDK and other OpenTelemetry users do not need this package: point the OTLP exporter at `POST /v1/traces` (see the main README). This path has not been tested against a real Vercel AI SDK app yet.

## Publishing (maintainers)

`tracemind-sdk` is not on npm yet and the name is free, so claim it:

```bash
cd sdk/typescript
npm login
npm test                     # builds and runs the tests; prepublishOnly runs it again
npm publish --access public
```

Then `npm install tracemind-sdk` works and the README install steps can be shortened.
