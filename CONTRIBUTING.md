# Contributing to TraceMind

Thanks for helping. TraceMind is a small project, so a focused fix or a clear bug report is genuinely useful.

## Good places to start

- Browse issues labelled [`good first issue`](https://github.com/Aayush-engineer/TraceMind/labels/good%20first%20issue).
- Or pick one of these (all are real gaps today):
  - **Pagination on the Traces page.** The API already supports `limit` and `offset`; the page only loads the latest 50 traces.
  - **Local models.** The LLM provider chain (`backend/core/llm.py`) supports Groq, OpenAI and Anthropic only. An OpenAI-compatible provider with a configurable base URL would cover Ollama, LM Studio and vLLM.
  - **A native LangChain callback handler** (`TraceMindCallbackHandler`).
  - **Try the OpenTelemetry endpoint with a real Vercel AI SDK or Mastra app.** The attribute mapping is written from the documented conventions and has not been tested against a real app. A working example or a bug report is valuable.
  - **More eval templates** (rubrics for summarization, extraction, and so on).

If you plan something bigger than a small fix, open an issue first so we can agree on the approach before you spend time on it.

## Set up (about 5 minutes, no Docker, no API key needed)

You need Python 3.11+ and, for the dashboard, Node 20.19+ (or 22.12+).

```bash
git clone https://github.com/Aayush-engineer/TraceMind
cd TraceMind

python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r backend/requirements.txt -r backend/requirements-dev.txt

python -m backend.demo                      # seeds a demo project and prints its id and API key
uvicorn backend.main:app --reload --port 8000

# in a second terminal
cd frontend && npm install && npm run dev   # http://localhost:3000
```

Paste the project id and API key printed by `backend.demo` into the dashboard. You will see sample data and can click around without any LLM key.

To score real traces you need a judge model. Copy `.env.example` to `.env` and set `GROQ_API_KEY` (or `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`).

The default install does not include torch. Semantic failure search then uses a built-in hashing embedder. To use sentence-transformers instead (about 1 GB), also install `backend/requirements-ml.txt`.

## Run the checks

One command runs everything CI runs, except the Docker step:

```bash
bash scripts/doctor.sh
```

It runs the backend tests, a static check for undefined names, the Python SDK tests, the frontend type-check and build, and a scan for committed API keys. It ends with `ALL CHECKS PASSED` or `SOME CHECKS FAILED`.

Individual pieces:

```bash
GROQ_API_KEY=test python -m pytest backend/tests -q                 # backend (no network needed)
PYTHONPATH=sdk/python python -m pytest sdk/python/tests -q          # Python SDK
cd sdk/typescript && npm ci && npm test                             # TypeScript SDK
```

The unit tests use a temporary SQLite database and stand-in judges, so they need no API key or network.

CI also runs `verify_all.py`, a 44-check end-to-end script against a live server. That step needs a real `GROQ_API_KEY` (the repo secret), because it scores real answers. Without a key, 42 of the 44 checks pass and the two hallucination checks fail with a clear 503. You can run it yourself with `uvicorn backend.main:app --port 8000` in one terminal and `python verify_all.py http://localhost:8000` in another.

## Where things live

```
backend/
  api/        FastAPI routes (traces, evals, labels, replay, otlp, ...)
  core/       eval engine, replay, regression detector, LLM provider chain, cost table
  db/         SQLAlchemy models and Alembic migrations
  worker/     background scoring, regression checks, retention
  tests/      pytest suite
frontend/src/ React + Vite dashboard (pages/, components/, lib/api.ts)
sdk/python/   Python SDK and the `tracemind` CLI
sdk/typescript/  Node/TypeScript SDK
action.yml    GitHub Action for the regression gate
```

## Changing the database

If you change a SQLAlchemy model, add an Alembic migration (Postgres tables come from migrations, not from `create_all`):

```bash
cd backend
alembic revision --autogenerate -m "describe your change"
```

Include the migration file in your PR. Where you can, avoid new tables: several features store their data in existing JSON columns for exactly this reason.

## Pull requests

- Keep each PR to one change. A feature and an unrelated bug fix are two PRs.
- Say what problem it solves, not only what it does. Link the issue if there is one.
- Add or update a test for new behaviour. Bug fixes should come with a test that fails without the fix.
- Run `bash scripts/doctor.sh` before you push.
- Update the README and `CHANGELOG.md` (under "Unreleased") if users will notice the change.

Code style: type hints on Python function signatures, no `any` in TypeScript, and commit messages like `feat: ...`, `fix: ...`, `docs: ...`.

## Security issues

Please do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).

## Questions

Use GitHub Discussions if it is enabled for the repo, or open an issue with the `question` label.

## License

By contributing you agree that your contribution is licensed under the MIT license of this project.
