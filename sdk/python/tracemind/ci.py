"""Quality gate for CI: run YOUR app on a TraceMind dataset, have TraceMind judge
the answers, and fail the build when quality drops.

    tracemind ci --dataset regression --cmd "python answer.py" --min-pass-rate 0.8

Exit codes: 0 = gate passed, 1 = quality gate failed, 2 = could not run the check
(TraceMind unreachable, dataset missing, judge run failed). Teams that do not want an
outage of the check to block merges can treat 2 as a warning.

Your app is called once per dataset example, either as a command
(`--cmd`: the example input arrives on stdin, the answer is read from stdout) or as a
Python function (`--func package.module:function`, str -> str, sync or async).
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

import httpx

EXIT_OK, EXIT_QUALITY, EXIT_INFRA = 0, 1, 2


class GateInfraError(RuntimeError):
    """The check itself could not run (not a quality failure)."""


# ── your app ─────────────────────────────────────────────────────────────────

def load_func(spec: str) -> Callable[[str], str]:
    if ":" not in spec:
        raise GateInfraError("--func must look like package.module:function")
    mod_name, fn_name = spec.split(":", 1)
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        fn = getattr(importlib.import_module(mod_name), fn_name)
    except (ImportError, AttributeError) as exc:
        raise GateInfraError(f"Cannot load {spec}: {exc}")

    def call(text: str) -> str:
        out = fn(text)
        if inspect.isawaitable(out):
            out = asyncio.run(out)  # type: ignore[arg-type]
        return str(out)
    return call


def command_app(cmd: str, timeout: float) -> Callable[[str], str]:
    argv = shlex.split(cmd)
    if not argv:
        raise GateInfraError("--cmd is empty")

    def call(text: str) -> str:
        p = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(f"exit code {p.returncode}: {(p.stderr or p.stdout).strip()[:200]}")
        return p.stdout.strip()
    return call


def run_app(app: Callable[[str], str], inputs: list[str], workers: int = 4) -> tuple[dict[str, str], dict[str, str]]:
    """Returns (outputs, errors) keyed by input. Failed examples get no output, so the
    judge run records them as failures instead of silently skipping them."""
    outputs: dict[str, str] = {}
    errors: dict[str, str] = {}

    def one(text: str):
        try:
            return text, app(text), None
        except Exception as exc:  # the app crashing is a quality failure, not an infra one
            return text, None, f"{type(exc).__name__}: {exc}"[:300]

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for text, out, err in pool.map(one, inputs):
            if err is None:
                outputs[text] = out  # type: ignore[assignment]
            else:
                errors[text] = err
    return outputs, errors


# ── the gate ─────────────────────────────────────────────────────────────────

def decide(pass_rate: float, min_pass_rate: float,
           baseline_pass_rate: Optional[float] = None,
           max_drop: Optional[float] = None) -> tuple[bool, list[str]]:
    """Returns (passed, reasons for failing)."""
    reasons = []
    if pass_rate + 1e-9 < min_pass_rate:
        reasons.append(f"pass rate {pass_rate:.0%} is below the minimum {min_pass_rate:.0%}")
    if max_drop is not None and baseline_pass_rate is not None \
            and pass_rate + 1e-9 < baseline_pass_rate - max_drop:
        reasons.append(f"pass rate {pass_rate:.0%} dropped more than {max_drop:.0%} "
                       f"from the baseline {baseline_pass_rate:.0%}")
    return (not reasons), reasons


@dataclass
class GateResult:
    passed:        bool
    pass_rate:     float
    avg_score:     float
    total:         int
    passed_cases:  int
    reasons:       list = field(default_factory=list)
    baseline:      Optional[float] = None
    min_pass_rate: float = 0.8
    max_drop:      Optional[float] = None
    run_id:        str = ""
    dataset:       str = ""
    failures:      list = field(default_factory=list)   # [{input, score, reasoning}]
    app_errors:    dict = field(default_factory=dict)
    was_baseline:  bool = False

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _check(r: httpx.Response, what: str):
    if r.status_code >= 400:
        raise GateInfraError(f"{what} failed: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def fetch_examples(client: httpx.Client, dataset: str) -> list[dict]:
    listing = _check(client.get("/api/datasets"), "Listing datasets")["datasets"]
    match = next((d for d in listing if d["name"] == dataset), None)
    if not match:
        raise GateInfraError(f"Dataset '{dataset}' not found in this project")
    examples = _check(client.get(f"/api/datasets/{match['id']}"), "Loading dataset")["examples"]
    if not examples:
        raise GateInfraError(f"Dataset '{dataset}' has no examples")
    return examples


def run_gate(client: httpx.Client, dataset: str, app: Callable[[str], str], *,
             criteria: list[str] | None = None, min_pass_rate: float = 0.8,
             max_drop: Optional[float] = None, baseline: bool = False,
             git_commit: str = "", workers: int = 4,
             poll_timeout: float = 600, poll_interval: float = 3,
             log: Callable[[str], None] = lambda m: None) -> GateResult:
    examples = fetch_examples(client, dataset)
    inputs = list(dict.fromkeys(e["input"] for e in examples))
    log(f"Running your app on {len(inputs)} examples from '{dataset}'...")
    outputs, app_errors = run_app(app, inputs, workers)
    if app_errors:
        log(f"  {len(app_errors)} example(s) crashed your app; they count as failures.")

    r = client.post("/api/evals/run", json={
        "dataset_name":   dataset,
        "name":           f"ci-{git_commit[:8] or int(time.time())}",
        "judge_criteria": criteria or ["accurate", "helpful"],
        "git_commit":     git_commit,
        "outputs":        outputs,
        "baseline":       baseline,
    })
    run_id = _check(r, "Starting the judge run")["run_id"]
    log(f"Judging answers (run {run_id})...")

    deadline = time.time() + poll_timeout
    data: dict = {}
    while time.time() < deadline:
        data = _check(client.get(f"/api/evals/{run_id}"), "Reading the run")
        if data.get("status") == "completed":
            break
        if data.get("status") == "failed":
            raise GateInfraError("The judge run failed on the TraceMind server")
        time.sleep(poll_interval)
    else:
        raise GateInfraError(f"Judge run did not finish within {poll_timeout:.0f}s")

    pass_rate = float(data.get("pass_rate") or 0.0)
    base_rate = None
    if max_drop is not None and not baseline:
        b = _check(client.get("/api/evals/baseline", params={"dataset_name": dataset}), "Reading the baseline")["baseline"]
        base_rate = b["pass_rate"] if b else None
        if b is None:
            log("No baseline run yet (run once on your main branch with --baseline); skipping the drop check.")

    ok, reasons = decide(pass_rate, min_pass_rate, base_rate, max_drop)
    failures = sorted((x for x in data.get("results", []) if not x.get("passed")),
                      key=lambda x: x.get("judge_score") or 0)[:10]
    return GateResult(
        passed=ok, pass_rate=pass_rate, avg_score=float(data.get("avg_score") or 0.0),
        total=int(data.get("total") or 0), passed_cases=int(data.get("passed") or 0),
        reasons=reasons, baseline=base_rate, min_pass_rate=min_pass_rate, max_drop=max_drop,
        run_id=run_id, dataset=dataset,
        failures=[{"input": f.get("input", ""), "score": f.get("judge_score"),
                   "reasoning": f.get("reasoning", "")} for f in failures],
        app_errors=app_errors, was_baseline=baseline,
    )


# ── output ───────────────────────────────────────────────────────────────────

def render_markdown(res: GateResult) -> str:
    icon = "✅" if res.passed else "❌"
    lines = [
        f"## {icon} TraceMind quality gate: {'passed' if res.passed else 'failed'}",
        "",
        "| | |", "|---|---|",
        f"| Dataset | `{res.dataset}` ({res.total} examples) |",
        f"| Pass rate | **{res.pass_rate:.0%}** ({res.passed_cases}/{res.total}) |",
        f"| Average score | {res.avg_score:.1f}/10 |",
        f"| Minimum | {res.min_pass_rate:.0%} |",
    ]
    if res.baseline is not None:
        lines.append(f"| Baseline (main) | {res.baseline:.0%} |")
    if res.was_baseline:
        lines.append("| Saved as | baseline for future pull requests |")
    for reason in res.reasons:
        lines.append(f"\n- **{reason}**")
    if res.app_errors:
        lines.append(f"\n{len(res.app_errors)} example(s) crashed your app, for example: "
                     f"`{next(iter(res.app_errors.values()))}`")
    if res.failures:
        lines += ["", "<details><summary>Lowest-scoring examples</summary>", "",
                  "| Score | Input | Why |", "|---|---|---|"]
        for f in res.failures[:5]:
            sc = f"{f['score']:.1f}" if isinstance(f.get("score"), (int, float)) else "-"
            lines.append(f"| {sc} | {f['input'][:80]!r} | {(f.get('reasoning') or '')[:120]} |".replace("\n", " "))
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"
