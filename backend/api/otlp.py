"""OpenTelemetry (OTLP/HTTP) trace ingest.

Any app that can export OpenTelemetry traces can send them to TraceMind with
no TraceMind SDK: Python, JavaScript/TypeScript (Vercel AI SDK, Mastra, ...),
OpenLLMetry/Traceloop, OpenInference and plain OTel GenAI instrumentation.

    OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:8000
    OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer ef_live_xxx

Both `application/json` and `application/x-protobuf` bodies are accepted, gzip
or not. The API key decides the project, exactly as for /api/traces/batch.
Spans that carry no LLM data (HTTP, database, ...) are skipped unless
OTLP_KEEP_ALL=true.
"""
import base64
import gzip
import json
import logging
import os
import re
import time
import zlib
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth import get_current_project
from ..core.limiter import limiter
from ..db.database import get_db
from ..db.models import Project
from .traces import SpanPayload, store_spans

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_OTLP_SPANS = 2000

_LLM_PREFIXES = ("gen_ai.", "llm.", "ai.", "openinference.", "traceloop.", "input.value", "output.value")
_HEX = re.compile(r"^[0-9a-fA-F]+$")


# ── attribute helpers ────────────────────────────────────────────────────────

def _any_value(v: dict) -> Any:
    """Convert an OTLP AnyValue to a plain Python value."""
    if not isinstance(v, dict):
        return v
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        try:
            return int(v["intValue"])          # int64 is a string in OTLP/JSON
        except (TypeError, ValueError):
            return v["intValue"]
    if "arrayValue" in v:
        return [_any_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return _attrs((v["kvlistValue"] or {}).get("values", []))
    if "bytesValue" in v:
        return v["bytesValue"]
    return None


def _attrs(items: Optional[list]) -> dict:
    out: dict = {}
    for kv in items or []:
        if isinstance(kv, dict) and "key" in kv:
            out[kv["key"]] = _any_value(kv.get("value", {}))
    return out


def _hex_id(value: Any, nbytes: int) -> str:
    """OTLP/JSON uses hex ids; protobuf->JSON gives base64. Normalise to hex."""
    if not value or not isinstance(value, str):
        return ""
    if len(value) == nbytes * 2 and _HEX.match(value):
        return value.lower()
    try:
        raw = base64.b64decode(value, validate=True)
        if len(raw) == nbytes:
            return raw.hex()
    except Exception:
        pass
    return value


def _first(attrs: dict, *keys: str) -> Any:
    for k in keys:
        v = attrs.get(k)
        if v not in (None, ""):
            return v
    return None


def _to_int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


# ── message extraction ───────────────────────────────────────────────────────

def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(t for t in (_content_text(c) for c in content) if t)
    if isinstance(content, dict):
        for k in ("text", "content", "value"):
            if k in content:
                return _content_text(content[k])
        if isinstance(content.get("parts"), list):
            return _content_text(content["parts"])
        return ""
    return str(content)


def _messages_text(raw: Any, want_last_user: bool) -> str:
    """Render a messages value (JSON string or list) as plain text."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return raw
    if isinstance(raw, dict):
        raw = raw.get("messages", [raw])
    if not isinstance(raw, list):
        return _content_text(raw)

    msgs = []
    for m in raw:
        if isinstance(m, dict):
            role = m.get("role") or m.get("type") or ""
            text = _content_text(m.get("parts") if m.get("parts") is not None else m.get("content"))
            if text:
                msgs.append((str(role), text))
        elif isinstance(m, str):
            msgs.append(("", m))
    if not msgs:
        return ""
    if want_last_user:
        convo = [(r, t) for r, t in msgs if r != "system"]
        users = [t for r, t in convo if r in ("user", "human")]
        if len(convo) <= 1 and users:
            return users[-1]
        if convo:
            return "\n".join(f"{r}: {t}" if r else t for r, t in convo)
    return "\n".join(t for _, t in msgs)


def _indexed(attrs: dict, prefix: str, suffixes: tuple) -> list[tuple[str, str]]:
    """Flattened attrs like gen_ai.prompt.0.content / llm.input_messages.0.message.content."""
    rows: dict[int, dict] = {}
    pat = re.compile(rf"^{re.escape(prefix)}\.(\d+)\.(.+)$")
    for k, v in attrs.items():
        m = pat.match(k)
        if m:
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = v
    out = []
    for i in sorted(rows):
        r = rows[i]
        role = ""
        text = ""
        for suf in suffixes:
            if suf in r and isinstance(r[suf], str) and suf.endswith("content"):
                text = r[suf]
            if suf.endswith("role") and suf in r:
                role = str(r[suf])
        if text:
            out.append((role, text))
    return out


def _extract_input(attrs: dict, events: list) -> str:
    v = _first(attrs, "gen_ai.input.messages")
    if v is not None:
        return _messages_text(v, True)
    v = _first(attrs, "input.value", "ai.prompt.messages", "ai.prompt", "gen_ai.prompt", "traceloop.entity.input")
    if v is not None:
        text = _messages_text(v, True) if isinstance(v, (list, dict)) or (isinstance(v, str) and v[:1] in "[{") else str(v)
        if isinstance(v, str) and v[:1] == "{":
            try:
                d = json.loads(v)
                if isinstance(d, dict) and "messages" in d:
                    text = _messages_text(d["messages"], True)
                elif isinstance(d, dict) and isinstance(d.get("prompt"), str):
                    text = d["prompt"]
            except ValueError:
                pass
        return text
    for prefix, suffixes in (("llm.input_messages", ("message.role", "message.content")),
                             ("gen_ai.prompt", ("role", "content"))):
        msgs = _indexed(attrs, prefix, suffixes)
        if msgs:
            users = [t for r, t in msgs if r in ("user", "human")]
            if users and len([1 for r, _ in msgs if r != "system"]) <= 1:
                return users[-1]
            return "\n".join(f"{r}: {t}" if r else t for r, t in msgs if r != "system")
    # older GenAI semconv: events
    texts = []
    for ev in events:
        if ev.get("name") in ("gen_ai.user.message", "gen_ai.content.prompt"):
            ea = _attrs(ev.get("attributes"))
            t = _first(ea, "content", "gen_ai.prompt")
            if t:
                texts.append(_content_text(t))
    return "\n".join(texts)


def _extract_output(attrs: dict, events: list) -> str:
    v = _first(attrs, "gen_ai.output.messages")
    if v is not None:
        return _messages_text(v, False)
    v = _first(attrs, "output.value", "ai.response.text", "ai.result.text", "gen_ai.completion", "traceloop.entity.output")
    if v is not None:
        if isinstance(v, str) and v[:1] in "[{":
            return _messages_text(v, False)
        return str(v)
    for prefix, suffixes in (("llm.output_messages", ("message.role", "message.content")),
                             ("gen_ai.completion", ("role", "content"))):
        msgs = _indexed(attrs, prefix, suffixes)
        if msgs:
            return "\n".join(t for _, t in msgs)
    texts = []
    for ev in events:
        if ev.get("name") in ("gen_ai.choice", "gen_ai.content.completion", "gen_ai.assistant.message"):
            ea = _attrs(ev.get("attributes"))
            t = _first(ea, "message", "content", "gen_ai.completion")
            if t:
                texts.append(_content_text(t))
    return "\n".join(texts)


# ── mapping ──────────────────────────────────────────────────────────────────

def _is_llm_span(attrs: dict) -> bool:
    return any(k.startswith(_LLM_PREFIXES) for k in attrs)


def otlp_to_spans(body: dict, project_name: str, keep_all: bool = False) -> list[SpanPayload]:
    """Convert an OTLP ExportTraceServiceRequest (as a dict) to SpanPayloads."""
    result: list[SpanPayload] = []
    for rs in body.get("resourceSpans", []) or []:
        res_attrs = _attrs((rs.get("resource") or {}).get("attributes"))
        service = res_attrs.get("service.name")
        for ss in rs.get("scopeSpans", rs.get("instrumentationLibrarySpans", [])) or []:
            for sp in ss.get("spans", []) or []:
                attrs = _attrs(sp.get("attributes"))
                events = sp.get("events") or []
                if not keep_all and not _is_llm_span(attrs):
                    continue

                span_id = _hex_id(sp.get("spanId"), 8)
                trace_id = _hex_id(sp.get("traceId"), 16)
                if not span_id or not trace_id:
                    continue

                start = _to_int(sp.get("startTimeUnixNano"))
                end = _to_int(sp.get("endTimeUnixNano"))
                duration_ms = max(0.0, (end - start) / 1e6) if start and end else 0.0
                timestamp = start / 1e9 if start else 0.0
                if not timestamp:
                    timestamp = time.time()

                status = sp.get("status") or {}
                code = status.get("code")
                is_error = code in (2, "2", "STATUS_CODE_ERROR", "ERROR")
                error = str(status.get("message") or "") if is_error else ""
                for ev in events:
                    if ev.get("name") == "exception":
                        ea = _attrs(ev.get("attributes"))
                        is_error = True
                        error = error or str(ea.get("exception.message") or ea.get("exception.type") or "exception")

                model = _first(attrs, "gen_ai.response.model", "gen_ai.request.model",
                               "llm.model_name", "ai.response.model", "ai.model.id")
                provider = _first(attrs, "gen_ai.provider.name", "gen_ai.system", "llm.provider",
                                  "llm.system", "ai.model.provider")
                if isinstance(provider, str):
                    provider = provider.split(".")[0].lower()
                tokens_in = _to_int(_first(attrs, "gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens",
                                           "llm.token_count.prompt", "ai.usage.promptTokens",
                                           "ai.usage.inputTokens"))
                tokens_out = _to_int(_first(attrs, "gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens",
                                            "llm.token_count.completion", "ai.usage.completionTokens",
                                            "ai.usage.outputTokens"))

                meta: dict = {"source": "otlp"}
                if provider:
                    meta["provider"] = str(provider)
                if model:
                    meta["model"] = str(model)
                if tokens_in:
                    meta["input_tokens"] = tokens_in
                if tokens_out:
                    meta["output_tokens"] = tokens_out
                if service:
                    meta["service"] = str(service)
                if sp.get("parentSpanId"):
                    meta["parent_span_id"] = _hex_id(sp["parentSpanId"], 8)
                op = _first(attrs, "gen_ai.operation.name", "openinference.span.kind", "ai.operationId")
                if op:
                    meta["operation"] = str(op)

                tool_calls = None
                tool_name = _first(attrs, "gen_ai.tool.name", "tool.name", "ai.toolCall.name")
                if tool_name:
                    tool_calls = [{
                        "name": str(tool_name),
                        "args": _first(attrs, "gen_ai.tool.call.arguments", "tool.parameters",
                                       "ai.toolCall.args", "input.value"),
                        "result": _first(attrs, "gen_ai.tool.call.result", "ai.toolCall.result",
                                         "output.value"),
                    }]

                result.append(SpanPayload(
                    span_id=span_id,
                    trace_id=trace_id,
                    project=project_name,
                    name=str(sp.get("name") or "span"),
                    input=_extract_input(attrs, events),
                    output=_extract_output(attrs, events),
                    error=error,
                    duration_ms=duration_ms,
                    metadata=meta,
                    status="error" if is_error else "success",
                    timestamp=timestamp,
                    tool_calls=tool_calls,
                ))
    return result


# ── request handling ─────────────────────────────────────────────────────────

def _read_body(raw: bytes, encoding: str) -> bytes:
    if encoding.lower() == "gzip":
        try:
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = d.decompress(raw, MAX_BODY_BYTES + 1)
        except (zlib.error, OSError):
            raise HTTPException(400, "Invalid gzip body")
        if len(data) > MAX_BODY_BYTES:
            raise HTTPException(413, "OTLP request too large")
        return data
    if encoding and encoding.lower() not in ("identity", ""):
        raise HTTPException(415, f"Unsupported Content-Encoding '{encoding}'; use gzip or none")
    return raw


def _protobuf_to_dict(data: bytes) -> dict:
    try:
        from google.protobuf.json_format import MessageToDict
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    except ImportError:
        raise HTTPException(415, "Protobuf OTLP needs the opentelemetry-proto package; "
                                 "install it or export OTLP/HTTP JSON (OTEL_EXPORTER_OTLP_PROTOCOL=http/json)")
    msg = ExportTraceServiceRequest()
    try:
        msg.ParseFromString(data)
    except Exception:
        raise HTTPException(400, "Invalid OTLP protobuf body")
    return MessageToDict(msg)


async def _handle(request: Request, project: Project, db: AsyncSession) -> Response:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(413, "OTLP request too large")
    raw = _read_body(await request.body(), request.headers.get("content-encoding", ""))
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(413, "OTLP request too large")

    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    is_proto = ctype in ("application/x-protobuf", "application/protobuf")
    if is_proto:
        body = _protobuf_to_dict(raw)
    elif ctype in ("application/json", ""):
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(400, "Invalid JSON body")
    else:
        raise HTTPException(415, f"Unsupported Content-Type '{ctype}'; use application/json or application/x-protobuf")
    if not isinstance(body, dict):
        raise HTTPException(400, "OTLP body must be an object")

    keep_all = os.getenv("OTLP_KEEP_ALL", "").lower() in ("1", "true", "yes")
    spans = otlp_to_spans(body, project.name, keep_all)
    if len(spans) > MAX_OTLP_SPANS:
        raise HTTPException(413, f"Too many spans in one request (max {MAX_OTLP_SPANS})")

    inserted, dups = await store_spans(db, project, spans) if spans else (0, 0)
    logger.info("OTLP: %d spans stored, %d duplicates, project '%s'", inserted, dups, project.name)

    if is_proto:
        return Response(status_code=200, content=b"", media_type="application/x-protobuf")
    return Response(status_code=200, content=b"{}", media_type="application/json")


@router.post("/v1/traces", include_in_schema=True)
@limiter.limit("300/minute")
async def otlp_traces(request: Request,
                      project: Project = Depends(get_current_project),
                      db: AsyncSession = Depends(get_db)):
    return await _handle(request, project, db)
