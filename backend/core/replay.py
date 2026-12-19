"""Replay real production traces on a candidate model before you switch to it.

For a sample of recent traces the candidate model answers the same input. The same
judge then scores the ORIGINAL answer and the CANDIDATE answer (both in this run, so a
change in judge behaviour cannot be mistaken for a change in the model). The result is a
paired comparison: quality difference with a confidence interval, pass rates, cost per
1,000 requests, latency and the examples that got worse.

Limits worth knowing (they are also returned in `notes`):
  * Traces whose SDK recorded the conversation (`capture_messages=True`) are replayed with
    their system prompt and chat history. Traces without it are replayed as one user message
    (pass `system` to add your prompt). Retrieved context and tool calls are never reproduced.
  * Costs for the candidate are estimated from character counts (about 4 per token)
    and the price table in cost_tracker, not from provider token counts.
"""
from __future__ import annotations

import asyncio
import math
import random
import statistics
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .conversation import FULL, PARTIAL, SINGLE, chat_messages, judge_input
from .cost_tracker import estimate_cost

KNOWN_PROVIDERS = ("groq", "openai", "anthropic")
PASS_THRESHOLD = 7.0
MATERIAL_DIFF = 1.0          # per-example change (points) that counts as better/worse
NON_INFERIORITY = 0.5        # average points we accept losing and still call it safe
MIN_SAMPLES = 10
MAX_INPUT_CHARS = 8_000
MAX_OUTPUT_TOKENS = 800

NOTES = [
    "Candidate cost is estimated from text length (about 4 characters per token) and the price table; "
    "override prices with MODEL_PRICES_JSON.",
    "Inputs and outputs of the sampled traces are sent to the candidate model's provider and to the judge.",
]


def parse_model(spec: str) -> tuple[Optional[str], str]:
    """'groq/openai/gpt-oss-20b' -> ('groq', 'openai/gpt-oss-20b');
    'fast' / 'smart' / unknown prefix -> (None, spec)."""
    head, _, rest = spec.partition("/")
    if head.lower() in KNOWN_PROVIDERS and rest:
        return head.lower(), rest
    return None, spec


def price_known(provider: str, model: str) -> bool:
    return estimate_cost(provider, model, 1_000_000, 1_000_000) > 0


def _tokens(text: str) -> int:
    return max(1, round(len(text or "") / 4))


# ── statistics (pure, unit-tested) ───────────────────────────────────────────

_T95 = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57, 6: 2.45, 7: 2.36, 8: 2.31, 9: 2.26,
        10: 2.23, 11: 2.20, 12: 2.18, 13: 2.16, 14: 2.14, 15: 2.13, 16: 2.12, 17: 2.11,
        18: 2.10, 19: 2.09, 20: 2.09, 25: 2.06, 30: 2.04, 40: 2.02, 60: 2.00}


def _t_crit(df: int) -> float:
    """Two-sided 95% t value. Uses the nearest tabulated df at or below `df`, which
    errs on the side of a wider (more cautious) interval."""
    if df <= 0:
        return float("inf")
    return _T95[max(k for k in _T95 if k <= df)]


def paired_summary(pairs: list[dict]) -> dict:
    """pairs: [{"orig": float, "cand": float}, ...] judge scores 0-10."""
    n = len(pairs)
    if n == 0:
        return {"n": 0}
    diffs = [p["cand"] - p["orig"] for p in pairs]
    mean_diff = statistics.fmean(diffs)
    if n > 1:
        sd = statistics.stdev(diffs)
        half = _t_crit(n - 1) * sd / math.sqrt(n)
    else:
        half = float("inf")
    return {
        "n": n,
        "avg_orig": round(statistics.fmean(p["orig"] for p in pairs), 2),
        "avg_cand": round(statistics.fmean(p["cand"] for p in pairs), 2),
        "mean_diff": round(mean_diff, 2),
        "ci_low": round(mean_diff - half, 2) if half != float("inf") else None,
        "ci_high": round(mean_diff + half, 2) if half != float("inf") else None,
        "pass_rate_orig": round(sum(p["orig"] >= PASS_THRESHOLD for p in pairs) / n, 3),
        "pass_rate_cand": round(sum(p["cand"] >= PASS_THRESHOLD for p in pairs) / n, 3),
        "better": sum(d >= MATERIAL_DIFF for d in diffs),
        "worse":  sum(d <= -MATERIAL_DIFF for d in diffs),
        "same":   sum(abs(d) < MATERIAL_DIFF for d in diffs),
    }


def verdict(summary: dict, cost: Optional[dict] = None) -> dict:
    """Plain-language call. 'safe' means: we are 95% sure the candidate is not more than
    0.5 points worse on average AND the pass rate did not fall by more than 5 points."""
    n = summary.get("n", 0)
    if n < MIN_SAMPLES:
        return {"status": "too_few",
                "text": f"Only {n} usable trace(s). Replay at least {MIN_SAMPLES} (30+ is better) before deciding."}
    low, high = summary["ci_low"], summary["ci_high"]
    drop = summary["pass_rate_orig"] - summary["pass_rate_cand"]
    cheaper = ""
    if cost and cost.get("saving_pct") is not None and cost["saving_pct"] > 0:
        cheaper = f" It would cut cost by about {cost['saving_pct']:.0f}%."
    if high is not None and high < -0.3:
        return {"status": "worse",
                "text": f"The candidate is worse: about {abs(summary['mean_diff']):.1f} points lower on average "
                        f"(95% range {low:.1f} to {high:.1f}). Do not switch."}
    if low is not None and low > -NON_INFERIORITY and drop <= 0.05:
        better = summary["mean_diff"] > 0.3 and low > 0
        return {"status": "better" if better else "safe",
                "text": ("The candidate looks better" if better else "The candidate is not worse")
                        + f": average change {summary['mean_diff']:+.1f} points (95% range {low:.1f} to {high:.1f}), "
                          f"pass rate {summary['pass_rate_orig']:.0%} to {summary['pass_rate_cand']:.0%}." + cheaper}
    return {"status": "inconclusive",
            "text": f"Not clear yet: average change {summary['mean_diff']:+.1f} points (95% range {low:.1f} to {high:.1f}), "
                    f"pass rate {summary['pass_rate_orig']:.0%} to {summary['pass_rate_cand']:.0%}. "
                    "Replay more traces, or read the worst examples below."}


def cost_comparison(orig_costs: list[float], cand_costs: list[float], known: bool) -> dict:
    orig = [c for c in orig_costs if c and c > 0]
    out = {"candidate_price_known": known, "original_cost_known": bool(orig)}
    cand_avg = statistics.fmean(cand_costs) if cand_costs else 0.0
    out["candidate_per_1k"] = round(cand_avg * 1000, 4) if known else None
    if orig:
        orig_avg = statistics.fmean(orig)
        out["original_per_1k"] = round(orig_avg * 1000, 4)
        out["saving_pct"] = round((1 - cand_avg / orig_avg) * 100, 1) if known and orig_avg > 0 else None
    else:
        out["original_per_1k"], out["saving_pct"] = None, None
    return out


# ── running a replay ─────────────────────────────────────────────────────────

@dataclass
class Sample:
    span_id: str
    input: str
    output: str
    duration_ms: float = 0.0
    cost_usd: float = 0.0
    tokens_in: int = 0
    conversation: Optional[dict] = None      # metadata["conversation"], when the SDK captured it


def fidelity_notes(counts: dict, system_given: bool) -> list[str]:
    """Say exactly how faithful this replay was, so nobody over-trusts it."""
    total = sum(counts.values()) or 1
    out = []
    what = ("the system prompt you passed and their recorded history" if system_given
            else "their recorded system prompt and history")
    if counts[FULL] == total:
        out.append("Every trace was replayed with " + ("the system prompt you passed and its recorded conversation history."
                   if system_given else "its recorded system prompt and conversation history."))
    else:
        if counts[FULL]:
            out.append(f"{counts[FULL]} of {total} traces were replayed with {what}.")
        if counts[PARTIAL]:
            out.append(f"{counts[PARTIAL]} of {total} had a conversation that was cut short or contained tool calls or "
                       "images; the candidate saw the recorded text only.")
        if counts[SINGLE]:
            out.append(f"{counts[SINGLE]} of {total} had no recorded conversation and were replayed as a single user "
                       "message" + ("" if system_given else
                       ". If your real prompt has a system prompt or history, enable capture_messages in the SDK "
                       "(or pass `system`), otherwise treat this as a rough guide") + ".")
    out.append("Retrieved context and tool calls are not reproduced.")
    return out


def pick_sample(rows: list[Sample], n: int, seed: str) -> list[Sample]:
    rows = [r for r in rows if r.input.strip() and r.output.strip()]
    rng = random.Random(seed)
    return rng.sample(rows, n) if len(rows) > n else rows


async def run_replay(
    samples: list[Sample], *, model_spec: str, system: str = "", criteria: Optional[list[str]] = None,
    concurrency: int = 4, on_progress: Callable[[int, int], None] = lambda d, t: None,
    judge=None, answer=None,
) -> dict:
    """`judge` and `answer` can be replaced in tests. By default they use the configured LLMs."""
    from .llm import chat

    provider, model = parse_model(model_spec)
    loop = asyncio.get_running_loop()

    def prepare(s: Sample):
        msgs, conv_system, fidelity = chat_messages(s.conversation, s.input)
        return msgs, (system or conv_system), fidelity       # an explicit `system` overrides the recorded one

    if answer is None:
        def answer_sample(s: Sample) -> str:
            msgs, sys_, _ = prepare(s)
            return chat([{"role": m["role"], "content": m["content"][:MAX_INPUT_CHARS]} for m in msgs],
                        system=sys_, model=model, max_tokens=MAX_OUTPUT_TOKENS, provider=provider)
    else:
        def answer_sample(s: Sample) -> str:         # test hook: answer(text)
            return answer(s.input)
    if judge is None:
        from .eval_metrics import evaluate_with_context

        async def judge(inp: str, out: str) -> float:
            r = await evaluate_with_context(input=inp[:MAX_INPUT_CHARS], output=out[:MAX_INPUT_CHARS],
                                            criteria=criteria or None)
            return float(r.score)

    sem = asyncio.Semaphore(max(1, concurrency))
    done = 0
    rows: list[dict] = []

    async def one(s: Sample):
        nonlocal done
        async with sem:
            row = {"span_id": s.span_id, "input": s.input[:600], "original_output": s.output[:800]}
            try:
                msgs, sys_, fidelity = prepare(s)
                row["fidelity"] = fidelity
                jin = judge_input(s.input, msgs, sys_, fidelity)
                t0 = time.time()
                cand = await loop.run_in_executor(None, answer_sample, s)
                latency = (time.time() - t0) * 1000
                orig_score, cand_score = await asyncio.gather(judge(jin, s.output), judge(jin, cand))
                if fidelity == SINGLE:
                    tokens_in = (s.tokens_in or _tokens(s.input)) + (_tokens(system) if system else 0)
                else:
                    tokens_in = s.tokens_in or (sum(_tokens(m["content"]) for m in msgs) + _tokens(sys_))
                row.update(candidate_output=cand[:800], orig=orig_score, cand=cand_score, latency_ms=latency,
                           orig_latency_ms=s.duration_ms, orig_cost=s.cost_usd,
                           tokens_in=tokens_in, tokens_out=_tokens(cand))
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"[:300]
            rows.append(row)
            done += 1
            on_progress(done, len(samples))

    await asyncio.gather(*(one(s) for s in samples))

    ok = [r for r in rows if "error" not in r]
    errors = [r for r in rows if "error" in r]
    if samples and not ok:
        raise RuntimeError(f"Every replay failed. First error: {errors[0]['error']}")

    counts = {FULL: 0, PARTIAL: 0, SINGLE: 0}
    for r in ok:
        counts[r.get("fidelity", SINGLE)] += 1
    summary = paired_summary([{"orig": r["orig"], "cand": r["cand"]} for r in ok])
    known = bool(provider) and price_known(provider, model)
    cand_costs = [estimate_cost(provider, model, r["tokens_in"], r["tokens_out"]) for r in ok] if known else []
    cost = cost_comparison([r["orig_cost"] for r in ok], cand_costs, known)
    lat_o = [r["orig_latency_ms"] for r in ok if r["orig_latency_ms"] > 0]
    worst, seen_inputs = [], set()
    for r in sorted(ok, key=lambda r: r["cand"] - r["orig"]):      # biggest drops first, one per distinct question
        if r["input"] not in seen_inputs:
            seen_inputs.add(r["input"])
            worst.append(r)
        if len(worst) == 5:
            break
    return {
        "model": model_spec,
        "summary": summary,
        "verdict": verdict(summary, cost),
        "cost": cost,
        "latency_ms": {"original_avg": round(statistics.fmean(lat_o), 0) if lat_o else None,
                       "candidate_avg": round(statistics.fmean(r["latency_ms"] for r in ok), 0) if ok else None},
        "worst": [{k: r[k] for k in ("span_id", "input", "original_output", "candidate_output", "orig", "cand")}
                  for r in worst if r["cand"] - r["orig"] < 0],
        "errors": len(errors),
        "first_error": errors[0]["error"] if errors else None,
        "conversation": counts,
        "notes": fidelity_notes(counts, bool(system)) + NOTES,
    }
