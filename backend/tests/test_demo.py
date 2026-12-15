"""`python -m backend.demo` must give a new user a populated dashboard."""
from backend import demo


def test_demo_seed_is_usable_and_idempotent(client):
    pid, key, n = demo.seed(reset=True)
    assert n >= 100
    hdr = {"Authorization": f"Bearer {key}"}

    r = client.get(f"/api/traces/project/{pid}?limit=200", headers=hdr)
    assert r.status_code == 200
    spans = r.json()["spans"]
    assert len(spans) >= 100
    assert any(s["status"] == "error" for s in spans)

    # the story: refunds fail in the last 6 hours
    failures = client.get(f"/api/traces/project/{pid}?min_score=3&limit=200", headers=hdr).json()["spans"]
    assert failures and all("refund" in (s["input"] or "").lower() or "money" in (s["input"] or "").lower()
                            for s in failures)

    # running it again reuses the same project and key
    pid2, key2, n2 = demo.seed()
    assert (pid2, key2, n2) == (pid, key, n)

    # --reset starts over with a new key
    _, key3, _ = demo.seed(reset=True)
    assert key3 != key
