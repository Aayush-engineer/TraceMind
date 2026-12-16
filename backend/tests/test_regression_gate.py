"""Failures -> regression dataset, and judging outputs submitted by CI."""
import asyncio
import time
import uuid

import pytest


def _project(client):
    name = f"rg-{uuid.uuid4().hex[:6]}"
    d = client.post("/api/projects", json={"name": name}).json()
    return d["id"], d["api_key"], name


def _ingest(client, key, name, inp, out, score):
    sid = uuid.uuid4().hex
    r = client.post("/api/traces/batch", headers={"Authorization": f"Bearer {key}"}, json={"spans": [{
        "span_id": sid, "trace_id": sid, "project": name, "name": "n", "input": inp, "output": out,
        "scores": {"overall": score}, "timestamp": time.time()}]})
    assert r.status_code == 202
    return sid


def _db_id(client, key, pid, sid):
    rows = client.get(f"/api/traces/project/{pid}?limit=200", headers={"Authorization": f"Bearer {key}"}).json()["spans"]
    return next(r["id"] for r in rows if r["span_id"] == sid)


def _examples(client, key, ds_id):
    return client.get(f"/api/datasets/{ds_id}", headers={"Authorization": f"Bearer {key}"}).json()["examples"]


# ── dataset from traces ──────────────────────────────────────────────────────

def test_requires_a_selection(client):
    _, key, _ = _project(client)
    r = client.post("/api/datasets/from-traces", headers={"Authorization": f"Bearer {key}"}, json={})
    assert r.status_code == 422


def test_human_labels_build_failure_and_golden_examples(client):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    bad  = _ingest(client, key, name, "refund?", "can't help", 8.0)
    good = _ingest(client, key, name, "hours?", "9 to 6", 9.0)
    _ingest(client, key, name, "unlabelled", "x", 9.0)
    client.post(f"/api/labels/span/{bad}",  headers=h, json={"label": "bad",  "note": "refused a valid request"})
    client.post(f"/api/labels/span/{good}", headers=h, json={"label": "good"})

    r = client.post("/api/datasets/from-traces", headers=h, json={"human_labels": True})
    assert r.status_code == 201
    body = r.json()
    assert body["added"] == 2 and body["total_examples"] == 2

    ex = {e["input"]: e for e in _examples(client, key, body["dataset_id"])}
    assert ex["refund?"]["expected"] == ""             # failure: no golden answer
    assert ex["hours?"]["expected"] == "9 to 6"        # golden: protect what works
    assert "unlabelled" not in ex


def test_low_scores_and_explicit_ids_and_dedupe(client):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    a = _ingest(client, key, name, "q-low", "bad answer", 2.0)
    _ingest(client, key, name, "q-high", "fine", 9.5)
    r = client.post("/api/datasets/from-traces", headers=h, json={"name": "lows", "max_score": 4})
    assert r.json()["added"] == 1
    # same trace again by explicit id: duplicate input is skipped
    r = client.post("/api/datasets/from-traces", headers=h,
                    json={"name": "lows", "span_ids": [_db_id(client, key, pid, a)]})
    assert r.json()["added"] == 0 and r.json()["skipped_duplicates"] == 1
    assert r.json()["total_examples"] == 1


def test_cannot_pull_another_projects_traces(client):
    pid_a, key_a, name_a = _project(client)
    _, key_b, _ = _project(client)
    sid = _ingest(client, key_a, name_a, "secret question", "secret", 1.0)
    db_id = _db_id(client, key_a, pid_a, sid)
    r = client.post("/api/datasets/from-traces", headers={"Authorization": f"Bearer {key_b}"},
                    json={"span_ids": [db_id, sid], "human_labels": True, "max_score": 10})
    assert r.json()["added"] == 0


# ── judging outputs submitted by CI ─────────────────────────────────────────

def _judge_stub(monkeypatch, score_for):
    from backend.core import eval_engine
    from backend.core.eval_metrics import EvalResult, EvalTask

    async def fake_eval(**kw):
        sc = score_for(kw["output"])
        return EvalResult(input=kw["input"], output=kw["output"], expected="", context="",
                          task_type=EvalTask.GENERAL, score=sc, passed=sc >= 7, dimensions={})
    monkeypatch.setattr(eval_engine, "evaluate_with_context", fake_eval)


def _wait_run(client, key, run_id, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        d = client.get(f"/api/evals/{run_id}", headers={"Authorization": f"Bearer {key}"}).json()
        if d["status"] in ("completed", "failed"):
            return d
        time.sleep(0.2)
    raise AssertionError("run did not finish")


def test_submitted_outputs_are_judged_and_missing_ones_fail(client, monkeypatch):
    _judge_stub(monkeypatch, lambda out: 9.0 if "good" in out else 2.0)
    _, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    client.post("/api/datasets", headers=h, json={"name": "ci", "examples": [
        {"input": "one"}, {"input": "two"}, {"input": "three"}]})

    r = client.post("/api/evals/run", headers=h, json={
        "project": name, "dataset_name": "ci", "git_commit": "abc123",
        "outputs": {"one": "good answer", "two": "bad answer"}})      # "three" is missing
    assert r.status_code == 200, r.text
    run = _wait_run(client, key, r.json()["run_id"])
    assert run["status"] == "completed"
    assert (run["total"], run["passed"], run["failed"]) == (3, 1, 2)
    assert run["git_commit"] == "abc123"
    assert all("judge_score" in x for x in run["results"])


def test_outputs_and_webhook_are_exclusive_and_capped(client):
    _, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    client.post("/api/datasets", headers=h, json={"name": "ci", "examples": [{"input": "one"}]})
    r = client.post("/api/evals/run", headers=h, json={
        "project": name, "dataset_name": "ci", "outputs": {"one": "x"}, "webhook_url": "http://example.com"})
    assert r.status_code == 400
    r = client.post("/api/evals/run", headers=h, json={
        "project": name, "dataset_name": "ci", "outputs": {str(i): "x" for i in range(1001)}})
    assert r.status_code == 413


def test_baseline_endpoint(client, monkeypatch):
    _judge_stub(monkeypatch, lambda out: 9.0)
    _, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    client.post("/api/datasets", headers=h, json={"name": "ci", "examples": [{"input": "one"}]})

    assert client.get("/api/evals/baseline?dataset_name=ci", headers=h).json() == {"baseline": None}
    assert client.get("/api/evals/baseline?dataset_name=nope", headers=h).status_code == 404

    # a normal PR run is not a baseline
    r = client.post("/api/evals/run", headers=h, json={"project": name, "dataset_name": "ci", "outputs": {"one": "a"}})
    _wait_run(client, key, r.json()["run_id"])
    assert client.get("/api/evals/baseline?dataset_name=ci", headers=h).json() == {"baseline": None}

    r = client.post("/api/evals/run", headers=h, json={
        "project": name, "dataset_name": "ci", "outputs": {"one": "a"}, "baseline": True, "git_commit": "main1"})
    _wait_run(client, key, r.json()["run_id"])
    b = client.get("/api/evals/baseline?dataset_name=ci", headers=h).json()["baseline"]
    assert b["pass_rate"] == 1.0 and b["git_commit"] == "main1"


def test_baseline_is_per_project(client, monkeypatch):
    _judge_stub(monkeypatch, lambda out: 9.0)
    _, key_a, name_a = _project(client)
    _, key_b, _ = _project(client)
    ha = {"Authorization": f"Bearer {key_a}"}
    client.post("/api/datasets", headers=ha, json={"name": "shared-name", "examples": [{"input": "one"}]})
    r = client.post("/api/evals/run", headers=ha, json={
        "project": name_a, "dataset_name": "shared-name", "outputs": {"one": "a"}, "baseline": True})
    _wait_run(client, key_a, r.json()["run_id"])
    hb = {"Authorization": f"Bearer {key_b}"}
    assert client.get("/api/evals/baseline?dataset_name=shared-name", headers=hb).status_code == 404
