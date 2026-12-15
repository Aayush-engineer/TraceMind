"""OTLP/HTTP trace ingest: JSON and protobuf, gzip, auth and the common
instrumentation conventions (OTel GenAI, Vercel AI SDK, OpenInference, Traceloop)."""
import gzip
import json
import time
import uuid

import pytest

from backend.api.otlp import otlp_to_spans


def _project(client):
    name = f"otlp-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/projects", json={"name": name})
    assert r.status_code == 201, r.text
    d = r.json()
    return d["id"], d["api_key"], name


def _attr(key, value):
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}   # int64 is a string in OTLP/JSON
    return {"key": key, "value": {"stringValue": str(value)}}


def _otlp(spans, service="my-app"):
    return {"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", service)]},
        "scopeSpans": [{"scope": {"name": "test"}, "spans": spans}],
    }]}


def _span(attrs, name="chat", trace=None, span=None, status=None, events=None):
    now = time.time_ns()
    s = {
        "traceId": trace or uuid.uuid4().hex,
        "spanId": span or uuid.uuid4().hex[:16],
        "name": name,
        "startTimeUnixNano": str(now),
        "endTimeUnixNano": str(now + 250_000_000),
        "attributes": [_attr(k, v) for k, v in attrs.items()],
    }
    if status:
        s["status"] = status
    if events:
        s["events"] = events
    return s


def _post(client, key, body, **kw):
    headers = {"Authorization": f"Bearer {key}"}
    headers.update(kw.pop("headers", {}))
    return client.post("/v1/traces", headers=headers, **kw)


def _trace(client, key, trace_id):
    r = client.get(f"/api/traces/{trace_id}", headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200, r.text
    return r.json()["spans"]


# ── auth ─────────────────────────────────────────────────────────────────────

def test_requires_api_key(client):
    assert client.post("/v1/traces", json={}).status_code == 401
    r = client.post("/v1/traces", json={}, headers={"Authorization": "Bearer ef_live_nope"})
    assert r.status_code == 401


def test_alias_path_works(client):
    _, key, _ = _project(client)
    r = client.post("/api/otlp/v1/traces", json={}, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200


# ── conventions ──────────────────────────────────────────────────────────────

def test_genai_semconv_json_messages(client):
    _, key, _ = _project(client)
    tid = uuid.uuid4().hex
    msgs_in = [{"role": "system", "parts": [{"type": "text", "content": "Be brief."}]},
               {"role": "user", "parts": [{"type": "text", "content": "Capital of France?"}]}]
    msgs_out = [{"role": "assistant", "parts": [{"type": "text", "content": "Paris."}], "finish_reason": "stop"}]
    body = _otlp([_span({
        "gen_ai.operation.name": "chat", "gen_ai.provider.name": "openai",
        "gen_ai.request.model": "gpt-4o-mini",
        "gen_ai.input.messages": json.dumps(msgs_in),
        "gen_ai.output.messages": json.dumps(msgs_out),
        "gen_ai.usage.input_tokens": 12, "gen_ai.usage.output_tokens": 3,
    }, trace=tid)])
    r = _post(client, key, body, json=body)
    assert r.status_code == 200
    (sp,) = _trace(client, key, tid)
    assert sp["input"] == "Capital of France?"
    assert sp["output"] == "Paris."
    assert sp["status"] == "success"
    assert sp["duration_ms"] == pytest.approx(250, abs=1)
    assert sp["metadata"]["model"] == "gpt-4o-mini"
    assert sp["metadata"]["provider"] == "openai"
    assert sp["metadata"]["input_tokens"] == 12
    assert sp["metadata"]["source"] == "otlp"
    assert sp["metadata"]["service"] == "my-app"


def test_vercel_ai_sdk_attributes():
    body = _otlp([_span({
        "ai.operationId": "ai.generateText.doGenerate",
        "ai.model.id": "gpt-4o", "ai.model.provider": "openai.chat",
        "ai.prompt": json.dumps({"messages": [{"role": "user", "content": [{"type": "text", "text": "Hi there"}]}]}),
        "ai.response.text": "Hello!",
        "ai.usage.promptTokens": 5, "ai.usage.completionTokens": 2,
    })])
    (sp,) = otlp_to_spans(body, "proj")
    assert sp.input == "Hi there"
    assert sp.output == "Hello!"
    assert sp.metadata["provider"] == "openai"
    assert sp.metadata["input_tokens"] == 5 and sp.metadata["output_tokens"] == 2


def test_openinference_flattened_messages():
    body = _otlp([_span({
        "openinference.span.kind": "LLM", "llm.model_name": "claude-haiku-5-5",
        "llm.input_messages.0.message.role": "user",
        "llm.input_messages.0.message.content": "2+2?",
        "llm.output_messages.0.message.role": "assistant",
        "llm.output_messages.0.message.content": "4",
        "llm.token_count.prompt": 4, "llm.token_count.completion": 1,
    })])
    (sp,) = otlp_to_spans(body, "proj")
    assert sp.input == "2+2?" and sp.output == "4"
    assert sp.metadata["model"] == "claude-haiku-5-5"
    assert sp.metadata["operation"] == "LLM"


def test_openinference_input_output_value():
    body = _otlp([_span({"input.value": "question", "output.value": "answer",
                         "openinference.span.kind": "CHAIN"})])
    (sp,) = otlp_to_spans(body, "proj")
    assert (sp.input, sp.output) == ("question", "answer")


def test_traceloop_indexed_prompt_attributes():
    body = _otlp([_span({
        "gen_ai.system": "OpenAI", "gen_ai.request.model": "gpt-4o",
        "gen_ai.prompt.0.role": "user", "gen_ai.prompt.0.content": "ping",
        "gen_ai.completion.0.content": "pong",
        "gen_ai.usage.prompt_tokens": 3, "gen_ai.usage.completion_tokens": 1,
    })])
    (sp,) = otlp_to_spans(body, "proj")
    assert sp.input == "ping" and sp.output == "pong"
    assert sp.metadata["provider"] == "openai"
    assert sp.metadata["output_tokens"] == 1


def test_legacy_genai_events():
    body = _otlp([_span({"gen_ai.system": "openai", "gen_ai.request.model": "gpt-4o"}, events=[
        {"name": "gen_ai.user.message", "attributes": [_attr("content", "legacy question")]},
        {"name": "gen_ai.choice", "attributes": [_attr("message", "legacy answer")]},
    ])])
    (sp,) = otlp_to_spans(body, "proj")
    assert sp.input == "legacy question" and sp.output == "legacy answer"


def test_tool_span_becomes_tool_call():
    body = _otlp([_span({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_weather",
                         "gen_ai.tool.call.arguments": '{"city":"Paris"}',
                         "gen_ai.tool.call.result": "sunny"})])
    (sp,) = otlp_to_spans(body, "proj")
    assert sp.tool_calls[0]["name"] == "get_weather"
    assert sp.tool_calls[0]["result"] == "sunny"


# ── filtering, errors, ids ───────────────────────────────────────────────────

def test_non_llm_spans_are_skipped_unless_keep_all(monkeypatch):
    body = _otlp([_span({"http.method": "GET", "http.url": "/health"}, name="GET /health"),
                  _span({"gen_ai.system": "openai", "gen_ai.request.model": "gpt-4o"})])
    assert len(otlp_to_spans(body, "proj")) == 1
    assert len(otlp_to_spans(body, "proj", keep_all=True)) == 2


def test_error_status_and_exception_event():
    body = _otlp([
        _span({"gen_ai.system": "openai"}, status={"code": 2, "message": "rate limited"}),
        _span({"gen_ai.system": "openai"}, events=[
            {"name": "exception", "attributes": [_attr("exception.message", "boom")]}]),
        _span({"gen_ai.system": "openai"}, status={"code": "STATUS_CODE_ERROR", "message": "bad"}),
    ])
    a, b, c = otlp_to_spans(body, "proj")
    assert (a.status, a.error) == ("error", "rate limited")
    assert (b.status, b.error) == ("error", "boom")
    assert c.status == "error"


def test_base64_ids_are_normalised_to_hex():
    import base64
    tid, sid = bytes(range(16)), bytes(range(8))
    body = _otlp([{"traceId": base64.b64encode(tid).decode(), "spanId": base64.b64encode(sid).decode(),
                   "name": "x", "startTimeUnixNano": "1", "endTimeUnixNano": "2",
                   "attributes": [_attr("gen_ai.system", "openai")]}])
    (sp,) = otlp_to_spans(body, "proj")
    assert sp.trace_id == tid.hex() and sp.span_id == sid.hex()


def test_spans_without_ids_are_dropped():
    body = _otlp([{"name": "x", "attributes": [_attr("gen_ai.system", "openai")]}])
    assert otlp_to_spans(body, "proj") == []


# ── transport ────────────────────────────────────────────────────────────────

def test_duplicate_spans_are_not_stored_twice(client):
    _, key, _ = _project(client)
    tid, sid = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    body = _otlp([_span({"input.value": "q", "output.value": "a"}, trace=tid, span=sid)])
    assert _post(client, key, body, json=body).status_code == 200
    assert _post(client, key, body, json=body).status_code == 200
    assert len(_trace(client, key, tid)) == 1


def test_gzip_body(client):
    _, key, _ = _project(client)
    tid = uuid.uuid4().hex
    body = _otlp([_span({"input.value": "zipped q", "output.value": "zipped a"}, trace=tid)])
    r = client.post("/v1/traces", content=gzip.compress(json.dumps(body).encode()),
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                             "Content-Encoding": "gzip"})
    assert r.status_code == 200
    assert _trace(client, key, tid)[0]["input"] == "zipped q"


def test_bad_requests(client):
    _, key, _ = _project(client)
    h = {"Authorization": f"Bearer {key}"}
    assert client.post("/v1/traces", content=b"{not json", headers={**h, "Content-Type": "application/json"}).status_code == 400
    assert client.post("/v1/traces", content=b"x", headers={**h, "Content-Type": "text/plain"}).status_code == 415
    assert client.post("/v1/traces", content=b"junk", headers={**h, "Content-Type": "application/json",
                                                              "Content-Encoding": "gzip"}).status_code == 400
    assert client.post("/v1/traces", content=b"[]", headers={**h, "Content-Type": "application/json"}).status_code == 400


def test_protobuf_body(client):
    pytest.importorskip("opentelemetry.proto.collector.trace.v1.trace_service_pb2")
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

    _, key, _ = _project(client)
    req = ExportTraceServiceRequest()
    sp = req.resource_spans.add().scope_spans.add().spans.add()
    tid = uuid.uuid4().bytes
    sp.trace_id, sp.span_id, sp.name = tid, uuid.uuid4().bytes[:8], "chat"
    sp.start_time_unix_nano, sp.end_time_unix_nano = 1_700_000_000_000_000_000, 1_700_000_000_500_000_000
    for k, v in {"gen_ai.system": "openai", "input.value": "proto q", "output.value": "proto a"}.items():
        sp.attributes.append(KeyValue(key=k, value=AnyValue(string_value=v)))
    r = client.post("/v1/traces", content=req.SerializeToString(),
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/x-protobuf"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-protobuf")
    (stored,) = _trace(client, key, tid.hex())
    assert (stored["input"], stored["output"]) == ("proto q", "proto a")
    assert stored["duration_ms"] == pytest.approx(500, abs=1)


def test_new_models_have_prices_and_cost_flows_through_otlp():
    from backend.core.cost_tracker import estimate_cost
    assert estimate_cost("groq", "openai/gpt-oss-20b", 1_000_000, 0) > 0
    assert estimate_cost("groq", "openai/gpt-oss-120b", 0, 1_000_000) > 0
    assert estimate_cost("anthropic", "claude-haiku-5-5", 1_000_000, 0) == pytest.approx(0.10)
    assert estimate_cost("anthropic", "claude-sonnet-5-5", 1_000_000, 1_000_000) == pytest.approx(12.0)

    body = _otlp([_span({"gen_ai.provider.name": "groq", "gen_ai.request.model": "openai/gpt-oss-20b",
                         "gen_ai.usage.input_tokens": 1000, "gen_ai.usage.output_tokens": 500,
                         "input.value": "q", "output.value": "a"})])
    (sp,) = otlp_to_spans(body, "proj")
    assert estimate_cost(sp.metadata["provider"], sp.metadata["model"],
                         sp.metadata["input_tokens"], sp.metadata["output_tokens"]) > 0
