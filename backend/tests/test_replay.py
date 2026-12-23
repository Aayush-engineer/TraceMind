"""Replay production traces on a candidate model."""
import asyncio
import time
import uuid

import pytest

from backend.core import replay as engine
from backend.core.replay import Sample


# ── pure logic ───────────────────────────────────────────────────────────────

def test_parse_model():
    assert engine.parse_model("groq/openai/gpt-oss-20b") == ("groq", "openai/gpt-oss-20b")
    assert engine.parse_model("anthropic/claude-haiku-5-5") == ("anthropic", "claude-haiku-5-5")
    assert engine.parse_model("fast") == (None, "fast")
    assert engine.parse_model("mystery/model") == (None, "mystery/model")


def test_price_known():
    assert engine.price_known("anthropic", "claude-haiku-5-5")
    assert not engine.price_known("groq", "some-new-model")


def _pairs(orig, cand):
    return [{"orig": o, "cand": c} for o, c in zip(orig, cand)]


def test_paired_summary_counts_and_interval():
    s = engine.paired_summary(_pairs([8, 8, 8, 8, 8, 8], [8, 8, 6, 9, 8, 8]))
    assert s["n"] == 6 and s["better"] == 1 and s["worse"] == 1 and s["same"] == 4
    assert s["pass_rate_orig"] == 1.0 and s["pass_rate_cand"] == round(5 / 6, 3)
    assert s["ci_low"] < s["mean_diff"] < s["ci_high"]
    one = engine.paired_summary(_pairs([8], [7]))
    assert one["ci_low"] is None
    assert engine.paired_summary([]) == {"n": 0}


def test_verdicts():
    same = engine.paired_summary(_pairs([8.0] * 20, [8.0, 8.2] * 10))
    assert engine.verdict(same)["status"] in ("safe", "better")

    worse = engine.paired_summary(_pairs([9.0] * 20, [6.0, 7.0] * 10))
    v = engine.verdict(worse)
    assert v["status"] == "worse" and "Do not switch" in v["text"]

    better = engine.paired_summary(_pairs([6.0, 6.5] * 10, [8.0, 8.5] * 10))
    assert engine.verdict(better)["status"] == "better"

    noisy = engine.paired_summary(_pairs([8, 3, 9, 4, 8, 2, 9, 3, 8, 4], [3, 9, 4, 8, 2, 9, 3, 8, 4, 9]))
    assert engine.verdict(noisy)["status"] == "inconclusive"

    assert engine.verdict(engine.paired_summary(_pairs([8] * 5, [8] * 5)))["status"] == "too_few"


def test_pass_rate_drop_blocks_safe_verdict():
    # mean barely changes but 4 of 20 examples flip from pass to fail
    orig = [8.0] * 20
    cand = [6.5] * 4 + [8.4] * 16
    s = engine.paired_summary(_pairs(orig, cand))
    assert s["pass_rate_orig"] - s["pass_rate_cand"] > 0.05
    assert engine.verdict(s)["status"] != "safe"


def test_cost_comparison():
    c = engine.cost_comparison([0.002, 0.004], [0.001, 0.001], known=True)
    assert c["original_per_1k"] == 3.0 and c["candidate_per_1k"] == 1.0 and c["saving_pct"] == round((1 - 1 / 3) * 100, 1)
    u = engine.cost_comparison([0.0, 0.0], [0.001], known=False)
    assert u["candidate_per_1k"] is None and u["saving_pct"] is None and not u["original_cost_known"]


def test_pick_sample_filters_and_is_reproducible():
    rows = [Sample(str(i), f"q{i}", f"a{i}") for i in range(100)] + [Sample("e", "", "a"), Sample("f", "q", " ")]
    a = engine.pick_sample(rows, 10, "seed")
    b = engine.pick_sample(rows, 10, "seed")
    assert [s.span_id for s in a] == [s.span_id for s in b] and len(a) == 10
    assert all(s.input.strip() and s.output.strip() for s in a)
    assert len(engine.pick_sample(rows[:3], 10, "x")) == 3


def _run(samples, **kw):
    return asyncio.run(engine.run_replay(samples, **kw))


def test_run_replay_report_with_stub_models():
    samples = [Sample(f"s{i}", f"question {i}", "old answer", duration_ms=800, cost_usd=0.004, tokens_in=100)
               for i in range(12)]

    async def judge(inp, out):
        return 3.0 if out.startswith("BAD") else 9.0

    def answer(text):
        return "BAD answer" if text.endswith("3") else "fine answer"

    seen = []
    rep = _run(samples, model_spec="anthropic/claude-haiku-5-5", judge=judge, answer=answer,
               on_progress=lambda d, t: seen.append((d, t)))
    assert rep["summary"]["n"] == 12 and rep["summary"]["worse"] == 1
    assert rep["worst"][0]["input"] == "question 3" and rep["worst"][0]["cand"] == 3.0
    assert rep["cost"]["candidate_price_known"] and rep["cost"]["saving_pct"] > 0
    assert rep["notes"] and seen[-1] == (12, 12) and rep["errors"] == 0


def test_failed_examples_are_reported_not_hidden():
    samples = [Sample(f"s{i}", f"q{i}", "a") for i in range(12)]

    def answer(text):
        if text == "q0":
            raise RuntimeError("model overloaded")
        return "ok"

    async def judge(i, o):
        return 8.0

    rep = _run(samples, model_spec="groq/openai/gpt-oss-20b", judge=judge, answer=answer)
    assert rep["errors"] == 1 and "overloaded" in rep["first_error"] and rep["summary"]["n"] == 11


def test_everything_failing_raises():
    def answer(text):
        raise RuntimeError("no key")

    async def judge(i, o):
        return 8.0

    with pytest.raises(RuntimeError, match="Every replay failed"):
        _run([Sample("a", "q", "a")], model_spec="groq/x", judge=judge, answer=answer)


# ── API ──────────────────────────────────────────────────────────────────────

def _project(client):
    name = f"rp-{uuid.uuid4().hex[:6]}"
    d = client.post("/api/projects", json={"name": name}).json()
    return d["id"], d["api_key"], name


def _ingest_many(client, key, name, n, span="qa", status="success"):
    spans = [{"span_id": uuid.uuid4().hex, "trace_id": uuid.uuid4().hex, "project": name, "name": span,
              "input": f"question {i}", "output": f"answer {i}", "status": status,
              "metadata": {"input_tokens": 1000, "output_tokens": 500, "provider": "anthropic", "model": "claude-sonnet-5-5"},
              "timestamp": time.time()} for i in range(n)]
    assert client.post("/api/traces/batch", headers={"Authorization": f"Bearer {key}"},
                       json={"spans": spans}).status_code == 202


@pytest.fixture
def stub_models(monkeypatch):
    from backend.core import replay
    real = replay.run_replay

    async def judge(inp, out):
        return 2.0 if out.startswith("cand-bad") else 8.0

    async def patched(samples, **kw):
        return await real(samples, answer=lambda t: "cand-bad" if t == "question 1" else "cand-ok",
                          judge=judge, **kw)
    monkeypatch.setattr(replay, "run_replay", patched)
    monkeypatch.setattr("backend.api.replay.provider_available", lambda name: True)


def _wait(client, key, rid, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        d = client.get(f"/api/replay/{rid}", headers={"Authorization": f"Bearer {key}"}).json()
        if d["status"] != "running":
            return d
        time.sleep(0.2)
    raise AssertionError("replay did not finish")


def test_replay_end_to_end(client, stub_models):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    _ingest_many(client, key, name, 14)
    r = client.post("/api/replay/run", headers=h, json={"model": "anthropic/claude-haiku-5-5", "samples": 14})
    assert r.status_code == 200 and r.json()["total"] == 14
    d = _wait(client, key, r.json()["replay_id"])
    assert d["status"] == "completed", d
    rep = d["report"]
    assert rep["summary"]["n"] == 14 and rep["summary"]["worse"] == 1
    assert rep["worst"][0]["input"] == "question 1"
    assert rep["verdict"]["status"] in ("safe", "better", "inconclusive", "worse")
    assert rep["cost"]["original_per_1k"] == 7.0 and rep["cost"]["candidate_price_known"]

    listing = client.get("/api/replay", headers=h).json()["replays"]
    assert listing[0]["replay_id"] == r.json()["replay_id"] and listing[0]["status"] == "completed"
    assert client.get("/api/ab", headers=h).json()["tests"] == []      # replays do not pollute A/B tests


def test_replay_validation(client, monkeypatch):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    assert client.post("/api/replay/run", headers=h, json={"model": "fast"}).status_code == 422
    assert client.post("/api/replay/run", headers=h, json={"model": "groq/x", "samples": 500}).status_code == 422
    monkeypatch.setattr("backend.api.replay.provider_available", lambda n: False)
    r = client.post("/api/replay/run", headers=h, json={"model": "groq/x"})
    assert r.status_code == 400 and "API key" in r.json()["detail"]
    monkeypatch.setattr("backend.api.replay.provider_available", lambda n: True)
    r = client.post("/api/replay/run", headers=h, json={"model": "groq/x"})
    assert r.status_code == 404 and "No successful traces" in r.json()["detail"]


def test_replay_ignores_failed_spans_and_filters_by_name(client, stub_models):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    _ingest_many(client, key, name, 5, status="error")
    _ingest_many(client, key, name, 4, span="other")
    assert client.post("/api/replay/run", headers=h, json={"model": "groq/x", "span_name": "qa"}).status_code == 404
    r = client.post("/api/replay/run", headers=h, json={"model": "groq/x", "span_name": "other"})
    assert r.status_code == 200 and r.json()["total"] == 4


def test_replay_is_per_project(client, stub_models):
    _, key_a, name_a = _project(client)
    _, key_b, name_b = _project(client)
    _ingest_many(client, key_a, name_a, 12)
    rid = client.post("/api/replay/run", headers={"Authorization": f"Bearer {key_a}"},
                      json={"model": "groq/x"}).json()["replay_id"]
    _wait(client, key_a, rid)
    hb = {"Authorization": f"Bearer {key_b}"}
    assert client.get(f"/api/replay/{rid}", headers=hb).status_code == 404
    assert client.get("/api/replay", headers=hb).json()["replays"] == []
    # B has no traces of its own, so B can never replay A's
    assert client.post("/api/replay/run", headers=hb, json={"model": "groq/x"}).status_code == 404


def test_pinned_provider_never_falls_back(monkeypatch):
    from backend.core import llm

    class Fake(llm._Provider):
        def __init__(self, name): self.name, self.calls = name, 0
        def is_available(self): return True
        def complete(self, *a): self.calls += 1; return f"from {self.name}"

    groq, anth = Fake("groq"), Fake("anthropic")
    chain = llm._ProviderChain.__new__(llm._ProviderChain)
    chain._providers = [groq, anth]
    chain._breakers = {"groq": llm._CircuitBreaker(), "anthropic": llm._CircuitBreaker()}
    assert chain.complete([{"role": "user", "content": "x"}], provider="anthropic") == "from anthropic"
    assert groq.calls == 0
    with pytest.raises(RuntimeError, match="not configured"):
        chain.complete([{"role": "user", "content": "x"}], provider="openai")
