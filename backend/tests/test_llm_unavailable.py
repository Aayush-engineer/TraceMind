"""A judge-model outage must surface as a clear 503, not a bare 500."""
import uuid

import pytest

from backend.core import llm
from backend.core.llm import LLMUnavailableError


def _key(client):
    d = client.post("/api/projects", json={"name": f"llm-{uuid.uuid4().hex[:6]}"}).json()
    return {"Authorization": f"Bearer {d['api_key']}"}


def test_hallucination_check_returns_503_when_judge_is_down(client, monkeypatch):
    def boom(*a, **k):
        raise LLMUnavailableError("All LLM providers failed. Last error: Connection error.")
    monkeypatch.setattr("backend.core.llm.chat", boom)
    r = client.post("/api/hallucination/check", headers=_key(client),
                    json={"question": "What is the capital of France?", "response": "Paris is the capital of France."})
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert "API key" in detail and "retry" in detail
    assert "Connection error" not in detail          # raw provider text stays in the logs


def test_all_providers_disabled_message_is_not_none():
    chain = llm._ProviderChain.__new__(llm._ProviderChain)

    class P:
        name = "groq"
    class Open:
        is_open = True
    chain._providers = [P()]
    chain._breakers = {"groq": Open()}
    with pytest.raises(LLMUnavailableError) as e:
        chain.complete([{"role": "user", "content": "hi"}])
    assert "None" not in str(e.value) and "temporarily disabled" in str(e.value)


def test_still_a_runtime_error():
    assert issubclass(LLMUnavailableError, RuntimeError)
