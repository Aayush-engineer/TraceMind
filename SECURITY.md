# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue.

Use GitHub's **Report a vulnerability** button on the repository's **Security** tab (private vulnerability reporting). Include what you found, how to reproduce it, and which version or commit you tested.

This is a small, volunteer-maintained project. I aim to acknowledge a report within a few days and will tell you what I plan to do about it. I can't promise a fix date, and there is no bug bounty.

## What is in scope

TraceMind stores traces that may contain your users' prompts and answers, so these matter most:

- One project reading or writing another project's data (cross-tenant access).
- Authentication or API-key bypass, including the WebSocket live feed.
- Server-side request forgery through user-supplied URLs (`webhook_url`, alert webhooks).
- Injection, or leaking API keys or stored data through logs or responses.

## What to know before you deploy

- **Single instance.** The background worker and the live-feed broadcaster are process-local. Run one backend instance.
- **Tenant isolation is enforced in application code**, not by database row-level security. It is covered by tests, but treat TraceMind as not yet hardened for hostile multi-tenant hosting.
- **Your data goes to your LLM provider.** The judge call sends each scored input and output to the provider you configure (Groq by default). Replay also sends sampled traces to the candidate model's provider. Don't point TraceMind at data you may not send there.
- **Webhooks to private addresses are blocked** by default. Setting `ALLOW_PRIVATE_WEBHOOKS=true` turns that protection off, so only use it for local development.
- **Keep API keys out of git.** Use `.env` (ignored by git) and rotate any key you may have committed.

## Supported versions

Only the latest commit on `main` receives security fixes.
