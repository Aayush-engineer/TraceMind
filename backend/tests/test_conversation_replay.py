"""Replay with the recorded system prompt and conversation history."""
import asyncio
import time
import uuid

import pytest

from backend.core import conversation as conv
from backend.core import replay as engine
from backend.core.replay import Sample


def _conv(messages, system="", **kw):
    return {"v": 1, "system": system, "messages": messages, "truncated": False, "lossy": False, **kw}


# ── cleaning what a client sends ─────────────────────────────────────────────

def test_clean_keeps_plain_text_and_drops_the_rest():
    c = conv.clean_conversation({"system": "Be brief.", "messages": [
        {"role": "user", "content": " hi "}, {"role": "tool", "content": "x"},
        {"role": "assistant", "content": 5}, {"role": "assistant", "content": ""},
        {"role": "assistant", "content": "hello"}, "junk", {"role": "user", "content": "bye"}]})
    assert [m["content"] for m in c["messages"]] == ["hi", "hello", "bye"] and c["system"] == "Be brief."


def test_clean_rejects_garbage():
    for bad in (None, "x", [], {}, {"messages": "no"}, {"messages": [{"role": "tool", "content": "x"}]}):
        assert conv.clean_conversation(bad) is None


def test_clean_bounds_size():
    big = {"system": "s" * 50_000, "messages": [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 9_000}
                                                 for i in range(60)]}
    c = conv.clean_conversation(big)
    assert c["truncated"] and len(c["system"]) == conv.MAX_SYSTEM_CHARS
    assert len(c["messages"]) <= conv.MAX_MESSAGES
    assert all(len(m["content"]) <= conv.MAX_MESSAGE_CHARS for m in c["messages"])
    assert sum(len(m["content"]) for m in c["messages"]) <= conv.MAX_TOTAL_CHARS


# ── what the candidate model is sent ─────────────────────────────────────────

def test_full_conversation_is_replayed_with_system_prompt():
    c = _conv([{"role": "user", "content": "Do you ship to India?"}, {"role": "assistant", "content": "Yes."},
               {"role": "user", "content": "How long does it take?"}], system="You are the store bot.")
    msgs, system, fid = conv.chat_messages(c, "How long does it take?")
    assert fid == conv.FULL and system == "You are the store bot." and len(msgs) == 3


def test_history_is_normalised_for_strict_providers():
    c = _conv([{"role": "assistant", "content": "Welcome!"}, {"role": "user", "content": "a"},
               {"role": "user", "content": "b"}, {"role": "assistant", "content": "c"},
               {"role": "user", "content": "d"}])
    msgs, _, _ = conv.chat_messages(c, "d")
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]       # starts with user, alternates
    assert msgs[0]["content"] == "a\n\nb"


def test_falls_back_to_single_message():
    for c in (None, {}, _conv([{"role": "assistant", "content": "I spoke last"}])):
        msgs, system, fid = conv.chat_messages(c, "the question")
        assert fid == conv.SINGLE and system == "" and msgs == [{"role": "user", "content": "the question"}]


def test_cut_or_lossy_conversations_are_partial():
    base = [{"role": "user", "content": "q"}]
    assert conv.chat_messages(_conv(base, truncated=True), "q")[2] == conv.PARTIAL
    assert conv.chat_messages(_conv(base, lossy=True), "q")[2] == conv.PARTIAL


def test_judge_sees_earlier_turns_only_when_there_are_any():
    assert conv.judge_input("q", [{"role": "user", "content": "q"}], "", conv.SINGLE) == "q"
    msgs = [{"role": "user", "content": "Do you ship to India?"}, {"role": "assistant", "content": "Yes."},
            {"role": "user", "content": "How long?"}]
    text = conv.judge_input("How long?", msgs, "You are the store bot.", conv.FULL)
    assert "Do you ship to India?" in text and "You are the store bot." in text and text.endswith("How long?")


# ── through the replay runner ────────────────────────────────────────────────

def _run(samples, **kw):
    # A private loop: asyncio.run() would clear the thread's current loop and break later tests
    # that call asyncio.get_event_loop().
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(engine.run_replay(samples, **kw))
    finally:
        loop.close()


def test_runner_sends_history_and_system_prompt_to_the_model(monkeypatch):
    sent = []

    def fake_chat(messages, system="", model="", max_tokens=0, provider=None, **k):
        sent.append({"messages": messages, "system": system, "provider": provider, "model": model})
        return "cand answer"
    monkeypatch.setattr("backend.core.llm.chat", fake_chat)

    async def judge(i, o):
        return 8.0
    c = _conv([{"role": "user", "content": "Do you ship to India?"}, {"role": "assistant", "content": "Yes."},
               {"role": "user", "content": "How long?"}], system="You are the store bot.")
    samples = [Sample(f"s{i}", "How long?", "5 days", conversation=c) for i in range(6)] + \
              [Sample(f"t{i}", "plain question", "plain answer") for i in range(6)]
    rep = _run(samples, model_spec="groq/openai/gpt-oss-20b", judge=judge)

    full = [x for x in sent if len(x["messages"]) == 3]
    single = [x for x in sent if len(x["messages"]) == 1]
    assert len(full) == 6 and len(single) == 6
    assert all(x["system"] == "You are the store bot." for x in full)
    assert all(x["system"] == "" for x in single)
    assert rep["conversation"] == {"full": 6, "partial": 0, "single_message": 6}
    assert any("6 of 12" in n and "capture_messages" in n for n in rep["notes"])


def test_explicit_system_overrides_the_recorded_one(monkeypatch):
    sent = []
    monkeypatch.setattr("backend.core.llm.chat",
                        lambda messages, system="", **k: sent.append(system) or "x")

    async def judge(i, o):
        return 8.0
    c = _conv([{"role": "user", "content": "q"}], system="recorded")
    _run([Sample(f"s{i}", "q", "a", conversation=c) for i in range(3)],
         model_spec="groq/openai/gpt-oss-20b", system="override", judge=judge)
    assert set(sent) == {"override"}


def test_all_full_report_says_so(monkeypatch):
    monkeypatch.setattr("backend.core.llm.chat", lambda messages, **k: "x")

    async def judge(i, o):
        return 8.0
    c = _conv([{"role": "user", "content": "q"}])
    rep = _run([Sample(f"s{i}", "q", "a", conversation=c) for i in range(3)],
               model_spec="groq/openai/gpt-oss-20b", judge=judge)
    assert rep["notes"][0].startswith("Every trace was replayed with its recorded system prompt")


# ── ingest and the API ───────────────────────────────────────────────────────

def _project(client):
    d = client.post("/api/projects", json={"name": f"cv-{uuid.uuid4().hex[:6]}"}).json()
    return d["api_key"], {"Authorization": f"Bearer {d['api_key']}"}


def test_ingest_stores_a_clean_conversation_and_drops_garbage(client):
    key, h = _project(client)
    good = {"system": "S", "messages": [{"role": "user", "content": "q"}, {"role": "tool", "content": "t"}]}
    spans = [{"span_id": "g1", "trace_id": "g1", "name": "n", "input": "q", "output": "a",
              "metadata": {"conversation": good, "model": "m"}, "timestamp": time.time()},
             {"span_id": "b1", "trace_id": "b1", "name": "n", "input": "q", "output": "a",
              "metadata": {"conversation": "not a dict", "model": "m"}, "timestamp": time.time()}]
    assert client.post("/api/traces/batch", headers=h, json={"spans": spans}).status_code == 202
    from backend.db.database import get_sync_db
    from backend.db.models import Span
    db = get_sync_db()
    try:
        g = db.query(Span).filter(Span.span_id == "g1").one().span_metadata
        b = db.query(Span).filter(Span.span_id == "b1").one().span_metadata
    finally:
        db.close()
    assert g["conversation"]["messages"] == [{"role": "user", "content": "q"}] and g["conversation"]["v"] == 1
    assert "conversation" not in b and b["model"] == "m"


def test_replay_api_uses_recorded_conversations(client, monkeypatch):
    key, h = _project(client)
    c = {"system": "You are the store bot.", "messages": [
        {"role": "user", "content": "Do you ship to India?"}, {"role": "assistant", "content": "Yes."},
        {"role": "user", "content": "How long?"}]}
    spans = [{"span_id": uuid.uuid4().hex, "trace_id": uuid.uuid4().hex, "name": "qa", "input": "How long?",
              "output": "5 days", "metadata": {"conversation": c}, "timestamp": time.time()} for _ in range(12)]
    assert client.post("/api/traces/batch", headers=h, json={"spans": spans}).status_code == 202

    sent = []
    monkeypatch.setattr("backend.core.llm.chat", lambda messages, system="", **k: sent.append((len(messages), system)) or "ok")

    async def judge(i, o):
        return 8.0
    from backend.core import replay
    real = replay.run_replay

    async def patched(samples, **kw):
        return await real(samples, judge=judge, **kw)
    monkeypatch.setattr(replay, "run_replay", patched)
    monkeypatch.setattr("backend.api.replay.provider_available", lambda n: True)

    r = client.post("/api/replay/run", headers=h, json={"model": "groq/openai/gpt-oss-20b", "samples": 12})
    assert r.status_code == 200
    t0 = time.time()
    while time.time() - t0 < 20:
        d = client.get(f"/api/replay/{r.json()['replay_id']}", headers=h).json()
        if d["status"] != "running":
            break
        time.sleep(0.2)
    assert d["status"] == "completed", d
    assert d["report"]["conversation"]["full"] == 12
    assert set(sent) == {(3, "You are the store bot.")}


def test_notes_do_not_claim_a_recorded_prompt_when_one_was_passed():
    assert "you passed" in engine.fidelity_notes({"full": 3, "partial": 0, "single_message": 0}, True)[0]
    assert "recorded system prompt" in engine.fidelity_notes({"full": 3, "partial": 0, "single_message": 0}, False)[0]
    mixed = engine.fidelity_notes({"full": 2, "partial": 1, "single_message": 3}, False)
    assert any("1 of 6" in n and "tool calls" in n for n in mixed) and any("capture_messages" in n for n in mixed)
