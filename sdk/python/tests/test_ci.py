"""tracemind ci: run the app on a dataset, have TraceMind judge it, gate the build."""
import json
import sys
import textwrap

import httpx
import pytest
from click.testing import CliRunner

from tracemind import ci as gate
from tracemind.cli import main as cli_main


def fake_server(pass_rate=1.0, baseline=None, run_status="completed", examples=None, seen=None):
    examples = examples if examples is not None else [{"id": "1", "input": "q1"}, {"id": "2", "input": "q2"}]

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/api/datasets":
            return httpx.Response(200, json={"datasets": [{"id": "d1", "name": "regression"}]})
        if path == "/api/datasets/d1":
            return httpx.Response(200, json={"examples": examples})
        if path == "/api/evals/run":
            body = json.loads(req.content)
            if seen is not None:
                seen["run"] = body
            return httpx.Response(200, json={"run_id": "r1"})
        if path == "/api/evals/baseline":
            return httpx.Response(200, json={"baseline": None if baseline is None else {"pass_rate": baseline}})
        if path == "/api/evals/r1":
            n = len(examples)
            return httpx.Response(200, json={
                "status": run_status, "pass_rate": pass_rate, "avg_score": 7.5, "total": n,
                "passed": round(pass_rate * n),
                "results": [{"input": "q2", "judge_score": 2.0, "passed": False, "reasoning": "wrong"}]})
        return httpx.Response(404, json={})
    return httpx.Client(base_url="http://tm.test", transport=httpx.MockTransport(handler))


# ── decide ───────────────────────────────────────────────────────────────────

def test_decide():
    assert gate.decide(0.9, 0.8) == (True, [])
    ok, why = gate.decide(0.7, 0.8)
    assert not ok and "below the minimum" in why[0]
    assert gate.decide(0.88, 0.5, baseline_pass_rate=0.9, max_drop=0.05)[0] is True
    ok, why = gate.decide(0.80, 0.5, baseline_pass_rate=0.9, max_drop=0.05)
    assert not ok and "dropped" in why[0]
    assert gate.decide(0.5, 0.5, baseline_pass_rate=None, max_drop=0.05)[0] is True   # no baseline yet
    assert gate.decide(0.8, 0.8)[0] is True                                            # boundary passes


# ── running the app ──────────────────────────────────────────────────────────

def test_run_app_collects_outputs_and_errors():
    def app(t):
        if t == "boom":
            raise ValueError("nope")
        return t.upper()
    out, err = gate.run_app(app, ["a", "boom", "b"], workers=2)
    assert out == {"a": "A", "b": "B"} and "ValueError" in err["boom"]


def test_command_app_stdin_stdout_and_failure():
    app = gate.command_app(f"{sys.executable} -c \"import sys; print(sys.stdin.read().upper())\"", 20)
    assert app("hi") == "HI"
    bad = gate.command_app(f"{sys.executable} -c \"import sys; sys.exit(3)\"", 20)
    with pytest.raises(RuntimeError, match="exit code 3"):
        bad("x")


def test_load_func_sync_and_async(tmp_path, monkeypatch):
    (tmp_path / "myapp_ci.py").write_text(textwrap.dedent("""
        def sync(t): return t + "!"
        async def asynchronous(t): return t + "?"
    """))
    monkeypatch.chdir(tmp_path)
    assert gate.load_func("myapp_ci:sync")("a") == "a!"
    assert gate.load_func("myapp_ci:asynchronous")("a") == "a?"
    with pytest.raises(gate.GateInfraError):
        gate.load_func("myapp_ci:missing")
    with pytest.raises(gate.GateInfraError):
        gate.load_func("no_colon")


# ── run_gate ─────────────────────────────────────────────────────────────────

def test_gate_passes_and_sends_outputs():
    seen = {}
    res = gate.run_gate(fake_server(1.0, seen=seen), "regression", lambda t: f"ans {t}",
                        git_commit="abcdef123456", poll_interval=0)
    assert res.passed and res.pass_rate == 1.0
    assert seen["run"]["outputs"] == {"q1": "ans q1", "q2": "ans q2"}
    assert seen["run"]["git_commit"] == "abcdef123456" and seen["run"]["baseline"] is False


def test_crashing_example_is_not_sent_so_it_fails():
    seen = {}
    def app(t):
        if t == "q2":
            raise RuntimeError("crash")
        return "ok"
    res = gate.run_gate(fake_server(0.5, seen=seen), "regression", app, min_pass_rate=0.8, poll_interval=0)
    assert "q2" not in seen["run"]["outputs"] and "q2" in res.app_errors
    assert not res.passed


def test_gate_fails_below_threshold_and_on_drop():
    res = gate.run_gate(fake_server(0.5), "regression", lambda t: "x", min_pass_rate=0.8, poll_interval=0)
    assert not res.passed and res.failures[0]["input"] == "q2"
    res = gate.run_gate(fake_server(0.8, baseline=0.95), "regression", lambda t: "x",
                        min_pass_rate=0.5, max_drop=0.05, poll_interval=0)
    assert not res.passed and res.baseline == 0.95
    res = gate.run_gate(fake_server(0.8), "regression", lambda t: "x",
                        min_pass_rate=0.5, max_drop=0.05, poll_interval=0)
    assert res.passed and res.baseline is None


def test_baseline_run_does_not_compare_to_itself():
    seen = {}
    res = gate.run_gate(fake_server(0.9, baseline=0.99, seen=seen), "regression", lambda t: "x",
                        min_pass_rate=0.5, max_drop=0.01, baseline=True, poll_interval=0)
    assert res.passed and seen["run"]["baseline"] is True


@pytest.mark.parametrize("kwargs, match", [
    ({"examples": []}, "no examples"),
    ({"run_status": "failed"}, "judge run failed"),
])
def test_infra_problems_raise(kwargs, match):
    with pytest.raises(gate.GateInfraError, match=match):
        gate.run_gate(fake_server(**kwargs), "regression", lambda t: "x", poll_interval=0)


def test_missing_dataset_is_infra_error():
    with pytest.raises(gate.GateInfraError, match="not found"):
        gate.run_gate(fake_server(), "other", lambda t: "x", poll_interval=0)


def test_timeout_is_infra_error():
    with pytest.raises(gate.GateInfraError, match="did not finish"):
        gate.run_gate(fake_server(run_status="running"), "regression", lambda t: "x",
                      poll_timeout=0.2, poll_interval=0.05)


def test_markdown_mentions_result_and_reasons():
    res = gate.run_gate(fake_server(0.5), "regression", lambda t: "x", min_pass_rate=0.8, poll_interval=0)
    md = gate.render_markdown(res)
    assert "failed" in md and "50%" in md and "below the minimum" in md and "q2" in md


# ── CLI ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACEMIND_API_KEY", "ef_live_test")
    monkeypatch.setenv("TRACEMIND_BASE_URL", "http://tm.test")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    return summary


def _run(monkeypatch, client, *args):
    monkeypatch.setattr(cli_main, "_client", lambda cfg: client)
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    return CliRunner().invoke(cli_main.cli, ["ci", *args])


def test_cli_exit_codes_and_outputs(monkeypatch, cli_env, tmp_path):
    cmd = f"{sys.executable} -c \"import sys; print('answer')\""
    out_json = tmp_path / "r.json"
    r = _run(monkeypatch, fake_server(1.0), "-d", "regression", "--cmd", cmd, "--json-out", str(out_json))
    assert r.exit_code == 0, r.output
    assert "quality gate: passed" in cli_env.read_text()
    assert json.loads(out_json.read_text())["passed"] is True

    r = _run(monkeypatch, fake_server(0.5), "-d", "regression", "--cmd", cmd)
    assert r.exit_code == 1 and "failed" in r.output

    r = _run(monkeypatch, fake_server(1.0), "-d", "nope", "--cmd", cmd)
    assert r.exit_code == 2 and "not found" in r.output


def test_cli_requires_exactly_one_app_option(monkeypatch, cli_env):
    r = _run(monkeypatch, fake_server(), "-d", "regression")
    assert r.exit_code == 2
    r = _run(monkeypatch, fake_server(), "-d", "regression", "--cmd", "x", "--func", "a:b")
    assert r.exit_code == 2


# ── tracemind replay ─────────────────────────────────────────────────────────

def _replay_server(status="completed", verdict_status="safe", post_status=200):
    report = {
        "summary": {"avg_orig": 8.0, "avg_cand": 7.9, "better": 2, "same": 26, "worse": 2,
                    "pass_rate_orig": 0.9, "pass_rate_cand": 0.9},
        "cost": {"candidate_per_1k": 0.5, "original_per_1k": 3.0},
        "latency_ms": {"original_avg": 900, "candidate_avg": 400},
        "verdict": {"status": verdict_status, "text": "The candidate is not worse."},
        "worst": [{"orig": 9, "cand": 4, "input": "refund?", "original_output": "30 days", "candidate_output": "idk"}],
        "errors": 0,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/replay/run":
            if post_status != 200:
                return httpx.Response(post_status, json={"detail": "No API key for 'groq'"})
            return httpx.Response(200, json={"replay_id": "rp_1", "total": 30})
        if req.url.path == "/api/replay/rp_1":
            return httpx.Response(200, json={"status": status, "progress": {"done": 30, "total": 30},
                                             "report": report if status == "completed" else None,
                                             "error": "boom" if status == "failed" else None})
        return httpx.Response(404, json={})
    return httpx.Client(base_url="http://tm.test", transport=httpx.MockTransport(handler))


def test_cli_replay_prints_report(monkeypatch, cli_env):
    monkeypatch.setattr(cli_main, "_client", lambda cfg: _replay_server())
    r = CliRunner().invoke(cli_main.cli, ["replay", "-m", "groq/openai/gpt-oss-20b"])
    assert r.exit_code == 0, r.output
    assert "not worse" in r.output and "$3.00 -> $0.50" in r.output and "900ms -> 400ms" in r.output
    assert "refund?" in r.output


def test_cli_replay_fail_if_worse_and_errors(monkeypatch, cli_env):
    monkeypatch.setattr(cli_main, "_client", lambda cfg: _replay_server(verdict_status="worse"))
    assert CliRunner().invoke(cli_main.cli, ["replay", "-m", "groq/x", "--fail-if-worse"]).exit_code == 1
    assert CliRunner().invoke(cli_main.cli, ["replay", "-m", "groq/x"]).exit_code == 0

    monkeypatch.setattr(cli_main, "_client", lambda cfg: _replay_server(status="failed"))
    r = CliRunner().invoke(cli_main.cli, ["replay", "-m", "groq/x"])
    assert r.exit_code == 2 and "boom" in r.output

    monkeypatch.setattr(cli_main, "_client", lambda cfg: _replay_server(post_status=400))
    r = CliRunner().invoke(cli_main.cli, ["replay", "-m", "groq/x"])
    assert r.exit_code == 2 and "No API key" in r.output


# ── default server ───────────────────────────────────────────────────────────

def test_sdk_defaults_to_local_server_not_a_hosted_one(monkeypatch):
    from tracemind import TraceMind
    from tracemind._config import default_base_url
    monkeypatch.delenv("TRACEMIND_BASE_URL", raising=False)
    assert default_base_url() == "http://localhost:8000"
    tm = TraceMind(api_key="ef_live_x", project="p")
    assert tm.base_url == "http://localhost:8000"
    monkeypatch.setenv("TRACEMIND_BASE_URL", "https://tm.example.com/")
    assert TraceMind(api_key="ef_live_x", project="p").base_url == "https://tm.example.com"
    assert TraceMind(api_key="ef_live_x", project="p", base_url="http://other:1/").base_url == "http://other:1"
