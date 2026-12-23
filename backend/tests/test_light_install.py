"""The default install has no torch: embeddings fall back to a built-in hasher."""
import math

import pytest

from backend.core import llm


@pytest.fixture
def hash_backend(monkeypatch):
    monkeypatch.setenv("EMBED_BACKEND", "hash")


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def test_backend_can_be_forced(monkeypatch):
    monkeypatch.setenv("EMBED_BACKEND", "hash")
    assert llm.embedding_backend() == "hash"
    assert llm.collection_suffix() == "_hash"
    monkeypatch.setenv("EMBED_BACKEND", "st")
    assert llm.embedding_backend() == "st"
    assert llm.collection_suffix() == ""


def test_falls_back_to_hash_without_sentence_transformers(monkeypatch):
    import importlib.util
    monkeypatch.delenv("EMBED_BACKEND", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None)
    assert llm.embedding_backend() == "hash"


def test_hash_embeddings_are_unit_vectors_of_expected_size(hash_backend):
    (v,) = llm.embed(["The refund policy answer was wrong"])
    assert len(v) == 384
    assert math.sqrt(sum(x * x for x in v)) == pytest.approx(1.0)


def test_hash_embeddings_are_deterministic(hash_backend):
    assert llm.embed(["same text"]) == llm.embed(["same text"])


def test_similar_failures_are_closer_than_unrelated_ones(hash_backend):
    a, b, c = llm.embed([
        "Input: how do I get a refund?\nOutput: I cannot help with that\nReason failed: refused a valid question",
        "Input: how can I get my refund?\nOutput: I cannot help with that\nReason failed: refused a valid question",
        "Input: translate hello to French\nOutput: Bonjour\nReason failed: formatting",
    ])
    assert _cos(a, b) > _cos(a, c) + 0.2


def test_empty_text_does_not_crash(hash_backend):
    (v,) = llm.embed([""])
    assert len(v) == 384
