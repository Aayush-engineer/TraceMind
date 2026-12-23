import os
import sys
import json
import time

try:
    import click
    import httpx
except ImportError:
    print("Error: click and httpx required. Run: pip install click httpx")
    sys.exit(1)



def _get_config() -> dict:
    api_key  = os.getenv("TRACEMIND_API_KEY", "")
    from .._config import default_base_url
    base_url = default_base_url()
    project  = os.getenv("TRACEMIND_PROJECT", "")
    return {"api_key": api_key, "base_url": base_url, "project": project}


def _client(cfg: dict) -> httpx.Client:
    if not cfg["api_key"]:
        click.echo("Error: TRACEMIND_API_KEY not set. Run: export TRACEMIND_API_KEY=ef_live_...")
        sys.exit(1)
    return httpx.Client(
        base_url = cfg["base_url"],
        headers  = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
        timeout  = 120,
    )


def _print_json(data: dict) -> None:
    click.echo(json.dumps(data, indent=2))


@click.group()
@click.version_option(version="0.3.0", prog_name="tracemind")
def cli() -> None:
    pass


@cli.group()
def project() -> None:
    pass


@project.command("create")
@click.argument("name")
@click.option("--description", "-d", default="", help="Project description")
def project_create(name: str, description: str) -> None:
    cfg = _get_config()
    r = httpx.post(
        f"{cfg['base_url']}/api/projects",
        json    = {"name": name, "description": description},
        timeout = 15,
    )
    if r.status_code == 201:
        data = r.json()
        click.echo(f"✓ Project created: {data['name']}")
        click.echo(f"  ID:      {data['id']}")
        click.echo(f"  API Key: {data['api_key']}")
        click.echo(f"\nSet env vars:")
        click.echo(f"  export TRACEMIND_API_KEY={data['api_key']}")
        click.echo(f"  export TRACEMIND_PROJECT={data['name']}")
    else:
        click.echo(f"Error {r.status_code}: {r.text[:200]}")
        sys.exit(1)


@project.command("list")
def project_list() -> None:
    cfg = _get_config()
    with _client(cfg) as client:
        r = client.get("/api/projects")
    if r.status_code == 200:
        projects = r.json()
        if not projects:
            click.echo("No projects found.")
            return
        for p in projects:
            click.echo(f"  {p['id']}  {p['name']:<30}  {p.get('span_count', 0)} spans")
    else:
        click.echo(f"Error: {r.text[:200]}")
        sys.exit(1)


@cli.group()
def eval() -> None:
    pass


@eval.command("run")
@click.option("--dataset",   "-d", required=True, help="Dataset name")
@click.option("--criteria",  "-c", default="accurate,helpful", help="Comma-separated judge criteria")
@click.option("--threshold", "-t", default=0.80,  help="Pass rate threshold (0-1)", type=float)
@click.option("--project",   "-p", default=None,  help="Project name (overrides env)")
@click.option("--wait/--no-wait", default=True,   help="Wait for completion and print results")
def eval_run(dataset: str, criteria: str, threshold: float,
             project: str | None, wait: bool) -> None:
    cfg = _get_config()
    project_name = project or cfg["project"]
    if not project_name:
        click.echo("Error: project required. Set TRACEMIND_PROJECT or use --project")
        sys.exit(1)

    criteria_list = [c.strip() for c in criteria.split(",")]

    with _client(cfg) as client:
        r = client.post("/api/evals/run", json={
            "project":        project_name,
            "dataset_name":   dataset,
            "judge_criteria": criteria_list,
            "name":           f"cli-{int(time.time())}",
        })

    if r.status_code != 200:
        click.echo(f"Error starting eval: {r.text[:200]}")
        sys.exit(1)

    run_id = r.json()["run_id"]
    click.echo(f"✓ Eval started: {run_id}")

    if not wait:
        click.echo(f"  Track: tracemind eval status {run_id}")
        return

    click.echo("  Waiting for completion...", nl=False)
    start = time.time()

    with _client(cfg) as client:
        while time.time() - start < 300:
            time.sleep(5)
            r = client.get(f"/api/evals/{run_id}")
            data = r.json()
            status = data.get("status", "")
            click.echo(".", nl=False)

            if status == "completed":
                break
            elif status == "failed":
                click.echo(f"\nEval failed")
                sys.exit(1)
        else:
            click.echo(f"\nTimeout after 5 minutes")
            sys.exit(1)

    click.echo()
    pass_rate = data.get("pass_rate", 0)
    avg_score = data.get("avg_score", 0)
    total     = data.get("total", 0)
    passed    = data.get("passed", 0)
    ci        = data.get("pass_rate_display", f"{pass_rate:.0%}")

    click.echo(f"\n{'='*50}")
    click.echo(f"  Results — {dataset}")
    click.echo(f"{'='*50}")
    click.echo(f"  Pass rate:  {ci}  ({passed}/{total})")
    click.echo(f"  Avg score:  {avg_score:.2f}/10")
    click.echo(f"  Threshold:  {threshold:.0%}")

    failures = [r for r in data.get("results", []) if not r.get("passed")]
    if failures:
        click.echo(f"\n  Top failures ({len(failures)} total):")
        for f in sorted(failures, key=lambda x: x.get("judge_score", 0))[:5]:
            score     = f.get("judge_score", 0)
            inp       = f.get("input", "")[:60]
            reasoning = f.get("reasoning", "")[:80]
            click.echo(f"  [{score:.1f}] {inp}")
            if reasoning:
                click.echo(f"         → {reasoning}")

    click.echo(f"\n{'='*50}")

    if pass_rate >= threshold:
        click.echo(f"  ✅ PASSED — {pass_rate:.0%} ≥ {threshold:.0%}")
        sys.exit(0)
    else:
        click.echo(f"  ❌ BLOCKED — {pass_rate:.0%} < {threshold:.0%}")
        sys.exit(1)


@eval.command("status")
@click.argument("run_id")
def eval_status(run_id: str) -> None:
    cfg = _get_config()
    with _client(cfg) as client:
        r = client.get(f"/api/evals/{run_id}")
    if r.status_code == 200:
        data = r.json()
        click.echo(f"Status:    {data.get('status', '?')}")
        click.echo(f"Pass rate: {data.get('pass_rate', 0):.0%}")
        click.echo(f"Avg score: {data.get('avg_score', 0):.2f}/10")
        click.echo(f"Cases:     {data.get('total', 0)}")
    elif r.status_code == 404:
        click.echo(f"Eval run '{run_id}' not found")
        sys.exit(1)
    else:
        click.echo(f"Error: {r.text[:200]}")
        sys.exit(1)


@cli.group()
def dataset() -> None:
    pass


@dataset.command("push")
@click.argument("file", type=click.Path(exists=True))
@click.option("--name", "-n", default=None, help="Dataset name (default: filename without extension)")
@click.option("--project", "-p", default=None)
def dataset_push(file: str, name: str | None, project: str | None) -> None:
    import pathlib

    cfg          = _get_config()
    project_name = project or cfg["project"]
    dataset_name = name or pathlib.Path(file).stem

    with open(file) as f:
        examples = json.load(f)

    if not isinstance(examples, list):
        click.echo("Error: file must contain a JSON array of examples")
        sys.exit(1)

    with _client(cfg) as client:
        r = client.post("/api/datasets", json={
            "name":        dataset_name,
            "description": f"Uploaded from {file}",
            "project":     project_name,
            "examples":    examples,
        })

    if r.status_code == 201:
        data = r.json()
        click.echo(f"✓ Dataset created: {data['name']}")
        click.echo(f"  ID:       {data['id']}")
        click.echo(f"  Examples: {len(examples)}")
    else:
        click.echo(f"Error {r.status_code}: {r.text[:200]}")
        sys.exit(1)


@dataset.command("list")
def dataset_list() -> None:
    cfg = _get_config()
    with _client(cfg) as client:
        r = client.get("/api/datasets")
    if r.status_code == 200:
        datasets = r.json()
        for d in datasets:
            click.echo(f"  {d['id']}  {d['name']:<30}  {d.get('example_count', 0)} examples")
    else:
        click.echo(f"Error: {r.text[:200]}")
        sys.exit(1)



@cli.command("ci")
@click.option("--dataset", "-d", required=True, help="Dataset to run (e.g. the regression set)")
@click.option("--cmd",  "app_cmd",  default=None, help="Command that answers: input on stdin, answer on stdout")
@click.option("--func", "app_func", default=None, help="Python function package.module:function (str -> str)")
@click.option("--min-pass-rate", default=0.80, show_default=True, type=float, help="Fail below this pass rate (0-1)")
@click.option("--max-drop", default=None, type=float, help="Also fail if the pass rate falls this far below the baseline (e.g. 0.05)")
@click.option("--baseline", is_flag=True, help="Save this run as the baseline (use on your main branch)")
@click.option("--criteria", "-c", default="accurate,helpful", show_default=True, help="Comma-separated judge criteria")
@click.option("--app-timeout", default=60.0, show_default=True, type=float, help="Seconds per example for --cmd")
@click.option("--workers", default=4, show_default=True, type=int, help="Examples answered in parallel")
@click.option("--timeout", default=600.0, show_default=True, type=float, help="Seconds to wait for judging")
@click.option("--git-commit", default=lambda: os.getenv("GITHUB_SHA", ""), help="Commit to record (default $GITHUB_SHA)")
@click.option("--json-out", default=None, help="Write the result as JSON to this file")
def ci(dataset, app_cmd, app_func, min_pass_rate, max_drop, baseline, criteria,
       app_timeout, workers, timeout, git_commit, json_out) -> None:
    """Run your app on a dataset in CI and fail the build if quality drops.

    Exit 0 = passed, 1 = quality gate failed, 2 = the check could not run.
    """
    from .. import ci as gate

    if bool(app_cmd) == bool(app_func):
        click.echo("Error: give exactly one of --cmd or --func", err=True)
        sys.exit(gate.EXIT_INFRA)
    cfg = _get_config()
    try:
        app = gate.command_app(app_cmd, app_timeout) if app_cmd else gate.load_func(app_func)
        with _client(cfg) as client:
            res = gate.run_gate(
                client, dataset, app,
                criteria=[c.strip() for c in criteria.split(",") if c.strip()],
                min_pass_rate=min_pass_rate, max_drop=max_drop, baseline=baseline,
                git_commit=git_commit, workers=workers, poll_timeout=timeout,
                log=lambda m: click.echo(m),
            )
    except gate.GateInfraError as exc:
        click.echo(f"Could not run the quality gate: {exc}", err=True)
        sys.exit(gate.EXIT_INFRA)
    except httpx.HTTPError as exc:
        click.echo(f"Could not reach TraceMind at {cfg['base_url']}: {exc}", err=True)
        sys.exit(gate.EXIT_INFRA)

    md = gate.render_markdown(res)
    click.echo("\n" + md)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    if json_out:
        with open(json_out, "w", encoding="utf-8") as fh:
            json.dump(res.as_dict(), fh, indent=2)
    sys.exit(gate.EXIT_OK if res.passed else gate.EXIT_QUALITY)



@cli.command("replay")
@click.option("--model", "-m", required=True, help="Candidate as provider/model, e.g. groq/openai/gpt-oss-20b")
@click.option("--samples", "-n", default=30, show_default=True, type=int, help="Production traces to replay (max 50)")
@click.option("--hours", default=168, show_default=True, type=int, help="Sample from the last N hours")
@click.option("--span-name", default=None, help="Only replay spans with this name")
@click.option("--system", default="", help="System prompt to use for every trace (overrides one recorded by the SDK)")
@click.option("--fail-if-worse", is_flag=True, help="Exit 1 when the candidate is clearly worse")
@click.option("--timeout", default=900.0, show_default=True, type=float, help="Seconds to wait")
def replay(model, samples, hours, span_name, system, fail_if_worse, timeout) -> None:
    """Replay real production traces on another model: is it safe to switch?

    The server answers each sampled input with the candidate, has the judge score
    the old and the new answer, and reports the quality change, cost and the examples
    that got worse. The server needs an API key for the candidate's provider.
    """
    import time as _time

    cfg = _get_config()
    body = {"model": model, "samples": samples, "since_hours": hours, "system": system}
    if span_name:
        body["span_name"] = span_name
    try:
        with _client(cfg) as client:
            r = client.post("/api/replay/run", json=body)
            if r.status_code >= 400:
                click.echo(f"Error: {r.json().get('detail', r.text)}", err=True)
                sys.exit(2)
            rid, total = r.json()["replay_id"], r.json()["total"]
            click.echo(f"Replaying {total} traces on {model} ...")
            deadline, last = _time.time() + timeout, -1
            while _time.time() < deadline:
                d = client.get(f"/api/replay/{rid}").json()
                done = (d.get("progress") or {}).get("done")
                if done is not None and done != last:
                    click.echo(f"  {done}/{total}")
                    last = done
                if d["status"] == "completed":
                    break
                if d["status"] == "failed":
                    click.echo(f"Replay failed: {d.get('error')}", err=True)
                    sys.exit(2)
                _time.sleep(3)
            else:
                click.echo("Timed out waiting for the replay", err=True)
                sys.exit(2)
    except httpx.HTTPError as exc:
        click.echo(f"Could not reach TraceMind at {cfg['base_url']}: {exc}", err=True)
        sys.exit(2)

    rep = d["report"]
    s, c, v = rep["summary"], rep["cost"], rep["verdict"]
    click.echo(f"\n{v['text']}\n")
    click.echo(f"  Score      {s['avg_orig']:.1f} -> {s['avg_cand']:.1f} / 10   ({s['better']} better, {s['same']} same, {s['worse']} worse)")
    click.echo(f"  Pass rate  {s['pass_rate_orig']:.0%} -> {s['pass_rate_cand']:.0%}")
    if c.get("candidate_per_1k") is not None:
        was = f"${c['original_per_1k']:.2f}" if c.get("original_per_1k") is not None else "unknown"
        click.echo(f"  Cost/1k    {was} -> ${c['candidate_per_1k']:.2f} (estimate)")
    else:
        click.echo("  Cost/1k    unknown (no price for this model; set MODEL_PRICES_JSON)")
    lat = rep["latency_ms"]
    if lat.get("original_avg") and lat.get("candidate_avg"):
        click.echo(f"  Latency    {lat['original_avg']:.0f}ms -> {lat['candidate_avg']:.0f}ms")
    if rep.get("errors"):
        click.echo(f"  {rep['errors']} trace(s) could not be replayed: {rep.get('first_error')}")
    for note in rep.get("notes", [])[:3]:          # how faithful the replay was: read this before trusting it
        click.echo(f"  Note: {note}")
    for w in rep["worst"][:3]:
        click.echo(f"\n  Worse ({w['orig']:.0f} -> {w['cand']:.0f}): {w['input'][:100]!r}")
        click.echo(f"    before: {w['original_output'][:100]!r}")
        click.echo(f"    after:  {w['candidate_output'][:100]!r}")
    sys.exit(1 if fail_if_worse and v["status"] == "worse" else 0)


@cli.group()
def agent() -> None:
    pass


@agent.command("ask")
@click.argument("query")
@click.option("--project", "-p", default=None)
def agent_ask(query: str, project: str | None) -> None:
    cfg          = _get_config()
    project_name = project or cfg["project"]
    if not project_name:
        click.echo("Error: project required. Set TRACEMIND_PROJECT or use --project")
        sys.exit(1)

    with _client(cfg) as client:
        r = client.post("/api/agent/analyze", json={
            "project_id": project_name,
            "query":      query,
        })

    if r.status_code != 200:
        click.echo(f"Error: {r.text[:200]}")
        sys.exit(1)

    run_id = r.json().get("run_id")
    click.echo(f"✓ Investigation started: {run_id}")
    click.echo("  Investigating...", nl=False)

    start = time.time()
    with _client(cfg) as client:
        while time.time() - start < 120:
            time.sleep(3)
            r = client.get(f"/api/agent/runs/{run_id}")
            data = r.json()
            status = data.get("status", "")
            click.echo(".", nl=False)
            if status in ("completed", "failed"):
                break

    click.echo()
    click.echo(f"\n{'='*50}")
    click.echo(f"  Root Cause Analysis")
    click.echo(f"{'='*50}")
    click.echo(data.get("answer", "No answer available"))

    steps = data.get("steps", [])
    if steps:
        click.echo(f"\n  Steps ({len(steps)} tool calls):")
        for step in steps:
            status = "✓" if step.get("success") else "✗"
            click.echo(f"  {status} {step.get('tool', '?')}  ({step.get('latency', 0)}ms)")


@cli.group()
def hallucination() -> None:
    pass


@hallucination.command("check")
@click.option("--question", "-q", required=True)
@click.option("--response", "-r", required=True)
@click.option("--context",  "-c", default="")
def hallucination_check(question: str, response: str, context: str) -> None:
    cfg = _get_config()
    with _client(cfg) as client:
        r = client.post("/api/hallucination/check", json={
            "question":  question,
            "response":  response,
            "context":   context,
            "fast_mode": False,
        })

    if r.status_code != 200:
        click.echo(f"Error: {r.text[:200]}")
        sys.exit(1)

    data = r.json()
    risk = data.get("overall_risk", "unknown")
    click.echo(f"Risk level: {risk.upper()}")
    click.echo(f"Score:      {data.get('hallucination_score', 0):.1f}/10")
    click.echo(f"Claims:     {data.get('total_claims', 0)}")
    click.echo(f"Summary:    {data.get('summary', '')}")

    claims = data.get("claims", [])
    if claims:
        click.echo("\nClaims:")
        for c in claims:
            marker = "⚠" if c.get("type") != "none" else "✓"
            click.echo(f"  {marker} [{c.get('type','none').upper()}] {c.get('text','')[:80]}")
            if c.get("evidence"):
                click.echo(f"    Evidence: {c['evidence'][:80]}")


def main() -> None:
    cli()


if __name__ == "__main__":
    main()