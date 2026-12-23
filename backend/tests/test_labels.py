"""Human labels and judge-vs-human agreement."""
import time
import uuid

import pytest

from backend.api.labels import agreement_stats


def _project(client):
    name = f"lab-{uuid.uuid4().hex[:6]}"
    d = client.post("/api/projects", json={"name": name}).json()
    return d["id"], d["api_key"], name


def _ingest(client, key, name, score, sid=None):
    sid = sid or uuid.uuid4().hex
    r = client.post("/api/traces/batch", headers={"Authorization": f"Bearer {key}"}, json={"spans": [{
        "span_id": sid, "trace_id": sid, "project": name, "name": "n", "input": "q", "output": "a",
        "scores": {"overall": score}, "timestamp": time.time()}]})
    assert r.status_code == 202
    return sid


def test_label_and_agreement_flow(client):
    _, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    sid = _ingest(client, key, name, 9.0)
    r = client.post(f"/api/labels/span/{sid}", headers=h, json={"label": "good", "note": "ok"})
    assert r.status_code == 200 and r.json()["human_score"] == 10.0
    out = client.get("/api/labels/judge-agreement", headers=h).json()
    assert out["n"] == 1 and out["verdict"] == "too_few_labels"

    assert client.delete(f"/api/labels/span/{sid}", headers=h).status_code == 200
    assert client.get("/api/labels/judge-agreement", headers=h).json() == {"n": 0}


def test_label_validation_and_auth(client):
    _, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    sid = _ingest(client, key, name, 5.0)
    assert client.post(f"/api/labels/span/{sid}", headers=h, json={}).status_code == 422
    assert client.post(f"/api/labels/span/{sid}", headers=h, json={"score": 11}).status_code == 422
    assert client.post(f"/api/labels/span/{sid}", json={"score": 5}).status_code == 401
    assert client.post("/api/labels/span/nope", headers=h, json={"score": 5}).status_code == 404


def test_cannot_label_another_projects_span(client):
    _, key_a, name_a = _project(client)
    _, key_b, _ = _project(client)
    sid = _ingest(client, key_a, name_a, 8.0)
    r = client.post(f"/api/labels/span/{sid}", headers={"Authorization": f"Bearer {key_b}"}, json={"score": 1})
    assert r.status_code == 404


def test_agreement_stats_perfect_and_biased():
    perfect = agreement_stats([(9, 9), (2, 2)] * 20)
    assert perfect["cohens_kappa"] == 1.0 and perfect["verdict"] == "trustworthy"
    assert perfect["mean_abs_error"] == 0

    generous = agreement_stats([(9, 4)] * 15 + [(8, 3)] * 15)
    assert generous["judge_bias"] == pytest.approx(5.0)
    assert generous["verdict"] == "needs_attention"


def test_agreement_stats_edge_cases():
    assert agreement_stats([]) == {"n": 0}
    one = agreement_stats([(8, 8)])
    assert one["n"] == 1 and "judge_bias_ci95" not in one
    flat = agreement_stats([(8, 8), (8, 8)])       # no variance: correlation undefined, no crash
    assert flat["correlation"] is None
    mixed = agreement_stats([(9, 2), (3, 8)] * 20)
    assert mixed["cohens_kappa"] < 0 and mixed["verdict"] == "needs_attention"


def test_dashboard_flow_label_by_db_id_and_list_shows_it(client):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    _ingest(client, key, name, 8.0)
    row = client.get(f"/api/traces/project/{pid}", headers=h).json()["spans"][0]
    assert row["human_score"] is None and row["span_id"]

    # the dashboard only knows the database id from the list
    r = client.post(f"/api/labels/span/{row['id']}", headers=h, json={"label": "bad"})
    assert r.status_code == 200
    row = client.get(f"/api/traces/project/{pid}", headers=h).json()["spans"][0]
    assert row["human_score"] == 0.0

    client.delete(f"/api/labels/span/{row['id']}", headers=h)
    row = client.get(f"/api/traces/project/{pid}", headers=h).json()["spans"][0]
    assert row["human_score"] is None


def test_label_on_unscored_span_is_saved_but_flagged(client):
    pid, key, name = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    sid = uuid.uuid4().hex
    client.post("/api/traces/batch", headers=h, json={"spans": [{
        "span_id": sid, "trace_id": sid, "project": name, "name": "n", "input": "q", "output": "a",
        "timestamp": time.time()}]})
    r = client.post(f"/api/labels/span/{sid}", headers=h, json={"label": "good"}).json()
    assert r["counts_toward_agreement"] is False
    assert client.get("/api/labels/judge-agreement", headers=h).json() == {"n": 0}
