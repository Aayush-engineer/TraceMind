# Changelog

## [Unreleased]

## [0.2.0] — 2026-12-23

### Added (a judge you can inspect)
- The background judge now returns **a score and one sentence of reasoning**, stored with the span (`metadata.judge.reason`) and shown in the trace panel. Before, it returned a bare number and you could not see why a trace got 9 or 2.
- The judge reads the **captured conversation** (earlier turns and a slice of the system prompt) when the SDK recorded it, and sees up to 2,500 characters of input and 2,000 of output (was 1,000 and 1,500).
- **Prompt-injection hardening:** the judged text is wrapped in tags the text cannot close, and the judge is told it is data. A bare-number reply is still accepted, so providers that ignore the JSON instruction keep working.
- `GET /api/labels/disagreements` and a **"Where you and the judge disagree"** card on the Overview page: the biggest gaps between your labels and the judge, with the judge's reason and your note. Thumbs only count when the pass/fail call flips.
- The demo data now includes judge reasons. The worker's scoring path now has tests (it had none).
- **Upgrade note:** the new prompt has a clearer rubric, so its scores can differ by a point or so from the old bare "rate 1-10" prompt. The regression detector compares recent scores with an earlier baseline, so right after upgrading you may see a small step in the quality chart or one early alert. It settles as the baseline fills with new-style scores.

### Fixed (dashboard colours)
- `--r0` was defined twice in `index.css`: as the red colour and as a 2px border radius. The radius won, so everything that used `var(--r0)` as a colour (low scores, error toasts, critical alerts, `.sig-r`, the "bad" markers) rendered uncoloured. The radius token is now `--rad0`.

### Added (faithful replay)
- **Replay can reproduce your real prompt.** SDKs can now store the system prompt and recent chat history with each span (`capture_messages=True` / `captureMessages: true` / `TRACEMIND_CAPTURE_MESSAGES=true`; Python OpenAI and Anthropic wrappers and the TypeScript `wrapOpenAI`). It is off by default, respects `redact_pii`, and `mask_inputs` disables it. The server bounds and validates what it receives (`backend/core/conversation.py`). Replay sends the recorded history and system prompt to the candidate, shows the judge the earlier turns, and reports how many traces were replayed in full, partially (cut short, or tool calls/images left out) or as a single message. `tracemind replay` prints those notes. `--system` overrides the recorded prompt. Not covered yet: `tracemind.auto()`'s Anthropic/Groq patches and OpenTelemetry ingest still record only the last user message.
### Docs
- New `SECURITY.md` (private reporting, scope, deployment caveats), a pull request template and issue-template config. `CONTRIBUTING.md` rewritten for the current setup (`bash scripts/doctor.sh`, demo data, no API key needed). README demo GIF recorded from the real dashboard and an evidence-based "How it compares" section.

### Fixed (API)
- When no judge model can answer (missing or wrong API key, network down, all providers temporarily disabled), endpoints now return **503 with an actionable message** instead of a bare 500, and the "Last error: None" message is gone. Raw provider errors stay in the server log.

### Fixed (dashboard)
- The hourly quality chart read the UTC clock as local time, so on a server outside UTC the newest hours were cut off and a fresh quality drop could be hidden.
- Overview could show 0 calls on first load in dev (React StrictMode) because two overlapping requests shared one cancelled fetch.

### Added
- TypeScript SDK 0.4.0, fixed and tested (18 tests against a real HTTP server): builds for both `import` and `require` (Node 18+), configures itself from `TRACEMIND_API_KEY` / `TRACEMIND_BASE_URL`, `project` is optional, `wrapOpenAI()` supports streaming and any OpenAI-compatible client (`{ provider: 'groq' }`), `shutdown()` for serverless and scripts. Runnable examples in `examples/node-quickstart`.
- CI workflow `sdk-typescript.yml` runs the SDK tests on Node 18, 20 and 22.
- Replay: `tracemind replay --model provider/model` (and a **Replay** dashboard page, `POST /api/replay/run`, `GET /api/replay/{id}`) re-runs sampled production traces on a candidate model, judges old and new answers together and reports a paired quality comparison with a 95% interval, pass rates, estimated cost per 1,000 requests, latency and the examples that got worse. Runs are stored in `ab_test_runs` (no migration) and hidden from `/api/ab`.
- LLM calls can be pinned to one provider (`chat(..., provider="anthropic")`) with no fallback.
- Regression gate: `tracemind ci --dataset X --cmd "..."` (or `--func pkg.mod:fn`) runs your app on a dataset, has TraceMind judge the answers and exits 0/1/2 (pass / quality failed / check could not run). Supports `--min-pass-rate`, `--max-drop` against a saved `--baseline`, a GitHub step summary and `--json-out`.
- Root `action.yml` (composite GitHub Action) and `examples/github-actions/quality-gate.yml`.
- `POST /api/datasets/from-traces` turns chosen, human-labelled or low-scoring traces into a regression dataset (deduplicated, tenant-scoped). Traces page buttons: ＋ ADD TO REGRESSION SET and FAILURES → REGRESSION SET.
- `POST /api/evals/run` accepts `outputs` (answers produced by your own code), `baseline`, and no longer requires `project`; `GET /api/evals/baseline?dataset_name=` returns the latest baseline run.
- Dashboard: 👍/👎 label buttons on every trace, a "TO LABEL" filter and a "Judge trust" card (kappa, pass/fail match, average error, judge bias) so you can see whether the automatic scores can be trusted. Trace lists now return `span_id` and `human_score`.
- OpenTelemetry ingest: `POST /v1/traces` (also `/api/otlp/v1/traces`) accepts OTLP/HTTP JSON and protobuf, gzip or plain. Understands OTel GenAI, Vercel AI SDK, OpenInference and Traceloop attributes.
- Human labels (`POST /api/labels/span/{span_id}`) and `GET /api/labels/judge-agreement` (mean error, bias with 95% interval, correlation, pass/fail agreement, Cohen's kappa, plain-language verdict).
- `python -m backend.demo` seeds a demo project so a fresh install shows data without an LLM key.
- Prices for gpt-oss (Groq) and Claude Haiku/Sonnet/Opus 5.5 and Fable 5.2, so costs no longer show $0.

### Changed
- **SDKs no longer default to the author's hosted demo server.** Python SDK, CLI, `tracemind.auto()` and the TypeScript SDK now send data to `http://localhost:8000` unless you set `TRACEMIND_BASE_URL` or pass `base_url`.
- A span's `project` field is now optional: the API key decides the project. A span naming a different project is still rejected with 403.
- Eval run results include `judge_score` (the CLI read a field that was never returned) plus `name` and `git_commit`.
- Default install no longer needs torch/sentence-transformers (about 1 GB less). A built-in hashing embedder is used unless `backend/requirements-ml.txt` is installed; Docker builds the ML image with `--build-arg WITH_ML=true`. Vector collections are suffixed per embedder so they are never mixed.

### Fixed (TypeScript SDK)
- Scores set with `log({ score })` and `span().score()` were sent where the server does not read them; token counts and costs from `wrapOpenAI` used names the server ignores, so cost always showed $0.
- Spans were lost whenever a flush failed; they are now kept (bounded) and retried.
- A script using the SDK never exited (the flush timer kept it alive), and a `SIGTERM` handler stopped the process from exiting on termination.
- The package could not be loaded on Node 18 and 20 (ES module output without a module type); it now ships separate ESM and CommonJS builds.

### Security
- Trace ingestion now trusts the API key, not the `project` field in the payload (a key could write spans into any project).
- `POST /api/alerts` can only create alerts for the authenticated project.
- WebSocket `/ws/{project_id}` requires `?token=<api key>` for that project.
- Eval/alert `webhook_url` values are SSRF-checked (private/loopback/metadata addresses rejected; `ALLOW_PRIVATE_WEBHOOKS` to opt out).
- Agent tools can no longer read another project's failures or write to another project's datasets/alerts.
- `POST /api/projects` rate-limited (10/hour/IP, `PROJECT_CREATE_LIMIT`).

### Fixed
- The Traces page's ERRORS filter did nothing; it now shows only failed spans.
- Evals with `webhook_url` passed a coroutine object to the judge instead of the agent's answer.
- Regression alerts were never delivered to webhooks; there was no way to set a project's webhook. Added `PUT /api/projects/{id}/webhook`.
- Regression checks mixed all projects together and filed every alert under the first project; now per project, de-duplicated (6h cooldown).
- Judge-failure sentinel scores (`-1`) were averaged into quality scores and faked regressions.
- Error rate used scored spans as denominator; now all spans.
- Re-sent spans (SDK retries) failed the whole batch with a 500; duplicates are now skipped. Batches capped at 500.
- Groq default models (`llama-3.1-8b-instant`, `llama-3.3-70b-versatile`) were retired on 2026-08-16; defaults are now `openai/gpt-oss-20b` / `-120b`, with token headroom for reasoning models. Anthropic defaults updated.
- Span scoring: batch of 20 (was 5), drains backlog without idling, sees up to 1000/1500 chars, gives up on a span after 3 failures.
- `/api/hallucination/consistency-check` called a method that did not exist.
- Metrics: `hours` is capped (was unbounded query fan-out); one query instead of two per hour; pass rate uses the same window as the average.
- Postgres in docker-compose: `postgresql+asyncpg://` URL broke the sync engine; TLS is now required only for remote hosts (`DB_SSL` to override).
- `frontend/Dockerfile` was missing; Live page hardcoded `ws://localhost:8000`.
- SDK silently dropped spans on any failed flush; it now retries network/5xx failures and warns once on auth/project errors.
- Missing `greenlet` dependency broke fresh installs; README clone path fixed.
- Live view now receives real-time `new_span` events.

### Added
- `scripts/doctor.sh` one-command health check; `MODEL_PRICES_JSON`, `TRACEMIND_MIN_QUALITY` etc. for tuning.

## [0.1.0] — 2026-04-08

### Added
- FastAPI backend with parallel LLM-as-judge eval engine
- ReAct agent with 4 memory types (in-context, KV, semantic, episodic)
- React dashboard — Dashboard, Traces, Evals, Datasets pages
- Python SDK with decorator, context manager, and manual log patterns
- TypeScript/Node.js SDK
- Background worker for async span scoring
- ChromaDB semantic search over past failures
- API key authentication on all endpoints
- WebSocket real-time dashboard updates
- Regression detection with configurable thresholds
- Alembic database migrations
- Rate limiting (slowapi)
- CSV export for eval results
- Slack webhook alerts
- 50 tests with GitHub Actions CI