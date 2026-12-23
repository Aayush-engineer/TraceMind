"""Regression tests for tenant isolation on ingest/alerts/WebSocket, the eval
webhook bug, SSRF guarding, per-project regression alerts and webhook delivery."""
import asyncio
import time
import uuid

import pytest


def _make_project(client, prefix="p"):
    name = f"{prefix}-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/projects", json={"name": name})
    assert r.status_code == 201, r.text
    d = r.json()
    return d["id"], d["api_key"], name


def _span(project, span_id=None, **kw):
    d = dict(span_id=span_id or uuid.uuid4().hex, trace_id="t", project=project,
             name="n", input="hi", output="hello", timestamp=time.time())
    d.update(kw)
    return d


# ── ingestion ────────────────────────────────────────────────────────────────

def test_cannot_ingest_into_another_project(client):
    _, key_a, name_a = _make_project(client, "ing-a")
    _, key_b, _      = _make_project(client, "ing-b")
    r = client.post("/api/traces/batch", headers={"Authorization": f"Bearer {key_b}"},
                    json={"spans": [_span(name_a)]})
    assert r.status_code == 403


def test_ingest_own_project_and_duplicates_are_skipped(client):
    pid, key, name = _make_project(client, "ing-c")
    hdr = {"Authorization": f"Bearer {key}"}
    s = _span(name, span_id="dup-" + uuid.uuid4().hex)
    assert client.post("/api/traces/batch", headers=hdr, json={"spans": [s]}).json()["accepted"] == 1
    again = client.post("/api/traces/batch", headers=hdr, json={"spans": [s]})
    assert again.status_code == 202 and again.json()["accepted"] == 0   # was a 500 before


def test_oversized_batch_rejected(client):
    _, key, name = _make_project(client, "ing-d")
    r = client.post("/api/traces/batch", headers={"Authorization": f"Bearer {key}"},
                    json={"spans": [_span(name) for _ in range(501)]})
    assert r.status_code == 413


# ── alerts ───────────────────────────────────────────────────────────────────

def test_cannot_create_alert_on_another_project(client):
    pid_a, key_a, _ = _make_project(client, "al-a")
    _, key_b, _     = _make_project(client, "al-b")
    r = client.post("/api/alerts", headers={"Authorization": f"Bearer {key_b}"},
                    json={"project_id": pid_a, "type": "x", "message": "fake"})
    assert r.status_code == 403
    alerts = client.get(f"/api/alerts/{pid_a}", headers={"Authorization": f"Bearer {key_a}"}).json()
    assert alerts["alerts"] == []


# ── websocket ────────────────────────────────────────────────────────────────

def test_websocket_requires_matching_api_key(client):
    from starlette.websockets import WebSocketDisconnect
    pid_a, key_a, _ = _make_project(client, "ws-a")
    _, key_b, _     = _make_project(client, "ws-b")

    for url in (f"/ws/{pid_a}", f"/ws/{pid_a}?token=ef_live_nope", f"/ws/{pid_a}?token={key_b}"):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url) as ws:
                ws.receive_json()

    with client.websocket_connect(f"/ws/{pid_a}?token={key_a}") as ws:
        assert ws.receive_json()["type"] == "metrics_update"


# ── SSRF guard + eval webhook ────────────────────────────────────────────────

def test_url_safety_blocks_internal_targets(monkeypatch):
    from backend.core.url_safety import validate_outbound_url, UnsafeURL
    monkeypatch.delenv("ALLOW_PRIVATE_WEBHOOKS", raising=False)
    for bad in ("http://127.0.0.1:8000/x", "http://169.254.169.254/latest/meta-data",
                "http://localhost/x", "file:///etc/passwd", "ftp://example.com",
                "http://user:pw@example.com/"):
        with pytest.raises(UnsafeURL):
            validate_outbound_url(bad)
    monkeypatch.setenv("ALLOW_PRIVATE_WEBHOOKS", "true")
    assert validate_outbound_url("http://127.0.0.1:9000/agent")


def test_eval_run_rejects_private_webhook_url(client, monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_WEBHOOKS", raising=False)
    _, key, name = _make_project(client, "ev-a")
    hdr = {"Authorization": f"Bearer {key}"}
    client.post("/api/datasets", headers=hdr, json={"name": "d", "examples": [{"input": "hi"}]})
    r = client.post("/api/evals/run", headers=hdr, json={
        "project": name, "dataset_name": "d", "webhook_url": "http://169.254.169.254/"})
    assert r.status_code == 400


def test_eval_webhook_output_reaches_the_judge(client, monkeypatch):
    """Before the fix the judge saw '<coroutine object ...>' instead of the agent's answer."""
    from backend.api import evals as evals_api
    from backend.db.database import get_sync_db
    from backend.db.models import Dataset, DatasetExample, EvalRun
    import httpx

    pid, _, _ = _make_project(client, "ev-b")
    db = get_sync_db()
    ds = Dataset(project_id=pid, name="d")
    db.add(ds); db.flush()
    ex = DatasetExample(dataset_id=ds.id, input="ping")
    db.add(ex)
    run = EvalRun(project_id=pid, dataset_id=ds.id, status="pending", total_cases=1)
    db.add(run); db.commit()
    run_id, ex_id = run.id, ex.id
    db.close()

    class Resp:
        text = '{"output": "pong from agent"}'
        def raise_for_status(self): pass
        def json(self): return {"output": "pong from agent"}
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp())

    seen = {}
    from backend.core import eval_engine
    from backend.core.eval_metrics import EvalResult, EvalTask

    async def fake_eval(**kw):
        seen["output"] = kw["output"]
        return EvalResult(input=kw["input"], output=kw["output"], expected="", context="",
                          task_type=EvalTask.GENERAL, score=9.0, passed=True, dimensions={})
    monkeypatch.setattr(eval_engine, "evaluate_with_context", fake_eval)

    req = evals_api.RunEvalRequest(project="x", dataset_name="d", webhook_url="http://agent.test/run")
    asyncio.run(evals_api._execute_eval_run(
        run_id, [{"id": ex_id, "input": "ping", "expected": "", "criteria": [], "category": "g"}], req))

    assert seen["output"] == "pong from agent"


# ── regression detection, per project ───────────────────────────────────────

def _add_spans(db, project_id, n, score, ago_s=60, error=""):
    from backend.db.models import Span
    now = time.time()
    for _ in range(n):
        db.add(Span(span_id=uuid.uuid4().hex, trace_id="t", project_id=project_id, name="n",
                    input="i", output="o", error=error, judge_score=score,
                    duration_ms=100.0, timestamp=now - ago_s))


def test_regressions_are_isolated_per_project_and_ignore_unscorable(client):
    from backend.db.database import get_sync_db
    from backend.worker.eval_worker import EvalWorker

    pid_bad, _, _  = _make_project(client, "rg-bad")
    pid_good, _, _ = _make_project(client, "rg-good")
    pid_noise, _, _ = _make_project(client, "rg-noise")
    db = get_sync_db()
    _add_spans(db, pid_bad, 12, 3.0)      # genuinely poor
    _add_spans(db, pid_good, 12, 9.0)     # healthy
    _add_spans(db, pid_noise, 12, 9.0)    # healthy...
    _add_spans(db, pid_noise, 30, -1.0)   # ...plus many judge failures (sentinel -1)
    db.commit(); db.close()

    m = EvalWorker()._collect_metrics()
    assert m[pid_bad]["recent"]["avg_score"] == pytest.approx(3.0)
    assert m[pid_good]["recent"]["avg_score"] == pytest.approx(9.0)
    # -1 sentinels must not drag the average down (they used to fake a regression)
    assert m[pid_noise]["recent"]["avg_score"] == pytest.approx(9.0)


def test_alert_goes_to_its_own_project_once_and_queues_webhook(client):
    from backend.core.regression_detector import RegressionDetector
    from backend.db.database import get_sync_db
    from backend.db.models import Alert, Project, WebhookDelivery
    from backend.worker.eval_worker import EvalWorker

    pid_a, _, _ = _make_project(client, "wh-a")
    pid_b, _, _ = _make_project(client, "wh-b")
    db = get_sync_db()
    db.query(Project).filter_by(id=pid_b).update({"webhook_url": "https://hooks.slack.com/services/T/B/x"})
    db.commit(); db.close()

    regs = asyncio.run(RegressionDetector().check_all(
        {"avg_score": 3.0, "avg_latency_ms": 100, "error_rate": 0.0, "count": 20},
        {"avg_score": 9.0, "avg_latency_ms": 100}))
    assert regs

    w = EvalWorker()
    assert w._save_alerts(pid_b, regs)                 # created
    assert w._save_alerts(pid_b, regs) == []           # same open alert is not duplicated

    db = get_sync_db()
    assert db.query(Alert).filter_by(project_id=pid_a).count() == 0
    assert db.query(Alert).filter_by(project_id=pid_b).count() == len(regs)
    hooks = db.query(WebhookDelivery).filter_by(project_id=pid_b).all()
    assert len(hooks) == len(regs)
    assert "text" in hooks[0].payload_json             # valid Slack incoming-webhook body
    assert db.query(WebhookDelivery).filter_by(project_id=pid_a).count() == 0
    db.close()


def test_detector_skips_quality_checks_when_too_few_scored_spans():
    from backend.core.regression_detector import RegressionDetector
    regs = asyncio.run(RegressionDetector().check_all(
        {"avg_score": None, "avg_latency_ms": 100, "error_rate": 0.0, "count": 50},
        {"avg_score": 9.0, "avg_latency_ms": 100}))
    assert regs == []


def test_set_project_webhook(client, monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_WEBHOOKS", raising=False)
    pid, key, _ = _make_project(client, "hk")
    hdr = {"Authorization": f"Bearer {key}"}
    assert client.put(f"/api/projects/{pid}/webhook", headers=hdr,
                      json={"webhook_url": "http://127.0.0.1/x"}).status_code == 400
    assert client.put(f"/api/projects/other/webhook", headers=hdr,
                      json={"webhook_url": None}).status_code == 404


# ── metrics / misc ──────────────────────────────────────────────────────────

def test_metrics_hours_is_capped(client):
    pid, key, _ = _make_project(client, "mt")
    r = client.get(f"/api/metrics/{pid}?hours=1000000", headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200 and len(r.json()["points"]) == 24 * 14


def test_metrics_pass_rate_uses_same_denominator(client):
    from backend.db.database import get_sync_db
    pid, key, _ = _make_project(client, "mt2")
    db = get_sync_db()
    _add_spans(db, pid, 2, 9.0); _add_spans(db, pid, 2, 4.0); _add_spans(db, pid, 10, -1.0)
    db.commit(); db.close()
    s = client.get(f"/api/metrics/{pid}/summary", headers={"Authorization": f"Bearer {key}"}).json()
    assert s["total_calls"] == 4 and s["pass_rate"] == 0.5


def test_db_ssl_only_for_remote_hosts(monkeypatch):
    from backend.db.database import _needs_ssl
    monkeypatch.delenv("DB_SSL", raising=False)
    assert not _needs_ssl("postgresql+asyncpg://u:p@db:5432/x")
    assert not _needs_ssl("postgresql://u:p@localhost/x")
    assert _needs_ssl("postgresql://u:p@ep-cool-123.neon.tech/x?sslmode=require")
    monkeypatch.setenv("DB_SSL", "disable")
    assert not _needs_ssl("postgresql://u:p@ep-cool-123.neon.tech/x")


def test_sync_url_strips_async_driver():
    from backend.db.database import _make_sync_url
    assert _make_sync_url("postgresql+asyncpg://u:p@db/x") == "postgresql://u:p@db/x"


def test_consistency_check_exists(monkeypatch):
    from backend.core import llm
    from backend.core.hallucination_detector import detector
    monkeypatch.setattr(llm, "chat", lambda **k: '{"consistent": false, "contradictions": ["a vs b"]}')
    out = asyncio.run(detector.consistency_check("q?", lambda q: "answer", n_variants=3))
    assert out["consistent"] is False and out["n_variants"] == 3


# ── SDK ─────────────────────────────────────────────────────────────────────

def _sdk():
    import os, sys
    from unittest.mock import patch
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "sdk", "python"))
    with patch("threading.Thread"):
        from tracemind.client import TraceMind
        return TraceMind(api_key="ef_live_x", project="p", base_url="http://localhost:1")


def test_sdk_keeps_spans_when_network_fails():
    c = _sdk()
    c._buffer = [{"span_id": str(i)} for i in range(3)]
    def boom(*a, **k): raise ConnectionError("down")
    c._http.post = boom
    c.flush()
    assert len(c._buffer) == 3            # previously silently dropped


def test_sdk_drops_on_auth_error_but_keeps_on_5xx():
    from unittest.mock import MagicMock
    c = _sdk()
    c._buffer = [{"span_id": "a"}]
    c._http.post = MagicMock(return_value=MagicMock(status_code=503, text=""))
    c.flush(); assert len(c._buffer) == 1
    c._http.post = MagicMock(return_value=MagicMock(status_code=401, text="bad key"))
    c.flush(); assert c._buffer == []


def test_sdk_trace_stream_works():
    """trace_stream() raised NameError (nested class referenced without its owner)."""
    c = _sdk()
    with c.trace_stream("s") as st:
        st.set_input("q"); st.add_chunk("he"); st.add_chunk("llo")
    assert c._buffer and c._buffer[-1]["output"] == "hello"


def test_span_without_project_goes_to_the_keys_project_but_other_names_are_rejected(client):
    import time, uuid
    d = client.post("/api/projects", json={"name": f"np-{uuid.uuid4().hex[:6]}"}).json()
    h = {"Authorization": f"Bearer {d['api_key']}"}
    span = lambda **kw: {"span_id": uuid.uuid4().hex, "trace_id": "t", "name": "n", "input": "i",
                         "output": "o", "timestamp": time.time(), **kw}
    r = client.post("/api/traces/batch", headers=h, json={"spans": [span()]})
    assert r.status_code == 202 and r.json()["accepted"] == 1
    r = client.post("/api/traces/batch", headers=h, json={"spans": [span(project="someone-elses")]})
    assert r.status_code == 403
    rows = client.get(f"/api/traces/project/{d['id']}", headers=h).json()["spans"]
    assert len(rows) == 1
