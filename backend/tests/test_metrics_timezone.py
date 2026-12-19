"""The hourly chart must not depend on the server's timezone."""
import os
import time
import uuid

import pytest


@pytest.fixture
def ist(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_newest_hours_are_in_the_chart_in_a_non_utc_timezone(client, ist):
    d = client.post("/api/projects", json={"name": f"tz-{uuid.uuid4().hex[:6]}"}).json()
    h = {"Authorization": f"Bearer {d['api_key']}"}
    now = time.time()
    spans = [{"span_id": uuid.uuid4().hex, "trace_id": "t", "name": "n", "input": "i", "output": "o",
              "timestamp": now - age_h * 3600, "scores": {"overall": score}}
             for age_h, score in [(0.2, 2.0), (1.5, 3.0), (3.0, 4.0), (20.0, 9.0)]]
    assert client.post("/api/traces/batch", headers=h, json={"spans": spans}).status_code == 202

    pts = client.get(f"/api/metrics/{d['id']}?hours=24", headers=h).json()["points"]
    assert len(pts) == 24
    assert sum(p["call_count"] for p in pts) == 4              # nothing falls off the end of the chart
    assert pts[-1]["call_count"] == 1 and pts[-1]["avg_score"] == 2.0   # the newest hour is the last point
