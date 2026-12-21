import time
import logging
from fastapi   import APIRouter, Depends, HTTPException
from pydantic  import BaseModel
from typing    import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from ..db.database import get_db
from ..db.models   import Span, Project
from ..core.auth import get_current_project
from ..core.limiter import limiter
from fastapi import Request
from ..core.cost_tracker import record_cost, estimate_cost
from ..core.ws import manager


router = APIRouter(dependencies=[Depends(get_current_project)])
logger = logging.getLogger(__name__)


class SpanPayload(BaseModel):
    span_id:     str
    trace_id:    str
    project:     str       = ""      # optional: the API key decides the project
    name:        str
    input:       str       = ""
    output:      str       = ""
    error:       str       = ""
    duration_ms: float     = 0.0
    scores:      Optional[dict] = None
    metadata:    Optional[dict] = None
    status:      str       = "success"
    timestamp:   float
    tool_calls:  Optional[list] = None
    expected_tools: Optional[list] = None


class BatchSpanPayload(BaseModel):
    spans: List[SpanPayload]


MAX_BATCH_SPANS = 500


async def store_spans(db: AsyncSession, project: Project, items: list) -> tuple[int, int]:
    """Insert spans for `project`, skipping span_ids we already have.

    Shared by the SDK endpoint (/batch) and OTLP ingest. Returns (inserted, duplicates).
    """
    # SDK retries re-send spans; span_id is globally unique, so skip ones we
    # already have instead of failing the whole batch on the unique constraint.
    incoming_ids = [s.span_id for s in items]
    existing = set((await db.execute(
        select(Span.span_id).where(Span.span_id.in_(incoming_ids))
    )).scalars().all())

    spans_to_insert = []
    seen = set(existing)
    for span_data in items:
        if span_data.span_id in seen:
            continue
        seen.add(span_data.span_id)

        manual_score = None
        if span_data.scores:
            scores = span_data.scores
            try:
                if "overall" in scores:
                    manual_score = float(scores["overall"])
                else:
                    manual_score = round(sum(float(v) for v in scores.values()) / len(scores), 2)
                manual_score = max(0.0, min(10.0, manual_score))
            except (TypeError, ValueError):
                manual_score = None

        meta = span_data.metadata or {}
        if "conversation" in meta:                       # bound and validate what the SDK sent
            from ..core.conversation import clean_conversation
            meta = {**meta}
            conv = clean_conversation(meta["conversation"])
            if conv:
                meta["conversation"] = conv
            else:
                meta.pop("conversation")
        tokens_in  = int(meta.get("input_tokens")  or 0)
        tokens_out = int(meta.get("output_tokens") or 0)
        cost = 0.0
        if tokens_in and meta.get("provider"):
            cost = estimate_cost(str(meta["provider"]), str(meta.get("model", "unknown")),
                                 tokens_in, tokens_out)

        spans_to_insert.append(Span(
            span_id     = span_data.span_id,
            trace_id    = span_data.trace_id,
            project_id  = project.id,
            name        = span_data.name,
            input       = span_data.input[:5000],
            output      = span_data.output[:5000],
            error       = span_data.error[:500],
            duration_ms = span_data.duration_ms,
            judge_score = manual_score,
            status      = span_data.status,
            span_metadata = meta,
            tokens_in   = tokens_in,
            tokens_out  = tokens_out,
            cost_usd    = cost,
            tool_calls_json = span_data.tool_calls or [],
            timestamp   = span_data.timestamp
        ))

    db.add_all(spans_to_insert)

    # Cost records are written in the same transaction as the spans.
    for sp in spans_to_insert:
        if sp.tokens_in and (sp.span_metadata or {}).get("provider"):
            await record_cost(
                db, project.id,
                provider      = str(sp.span_metadata.get("provider", "unknown")),
                model         = str(sp.span_metadata.get("model",    "unknown")),
                input_tokens  = sp.tokens_in,
                output_tokens = sp.tokens_out,
                span_name     = sp.name,
            )

    await db.commit()

    # Push to any open Live dashboards.
    for sp in spans_to_insert[:50]:
        await manager.broadcast(project.id, {
            "type": "new_span",
            "span": {
                "id": sp.id, "span_id": sp.span_id, "trace_id": sp.trace_id,
                "name": sp.name, "input": sp.input[:200], "output": sp.output[:200],
                "score": sp.judge_score, "status": sp.status,
                "duration_ms": sp.duration_ms, "timestamp": sp.timestamp,
                "has_error": bool(sp.error),
            },
        })

    logger.info("Ingested %d spans (%d duplicates skipped) for project '%s'",
                len(spans_to_insert), len(items) - len(spans_to_insert), project.name)

    return len(spans_to_insert), len(items) - len(spans_to_insert)


@router.post("/batch", status_code=202)
@limiter.limit("300/minute")
async def ingest_spans(
    request: Request,
    payload: BatchSpanPayload,
    project: Project      = Depends(get_current_project),
    db:      AsyncSession = Depends(get_db)
):
    if not payload.spans:
        return {"accepted": 0}
    if len(payload.spans) > MAX_BATCH_SPANS:
        raise HTTPException(413, f"Batch too large: max {MAX_BATCH_SPANS} spans per request")

    # The API key decides which project receives the data. A span that names a
    # different project is rejected, never silently written somewhere else; a span
    # that names none goes to the key's project (SDKs do not need to know the name).
    for span_data in payload.spans:
        if span_data.project and span_data.project not in (project.name, project.id):
            raise HTTPException(
                403,
                f"Span targets project '{span_data.project}' but this API key "
                f"belongs to '{project.name}'"
            )

    inserted, dups = await store_spans(db, project, payload.spans)
    return {
        "accepted":  inserted,
        "duplicates": dups,
        "note": "Spans without a manual score are auto-scored by the background worker"
    }


@router.get("/{trace_id}")
async def get_trace(
    trace_id: str,
    project:  Project = Depends(get_current_project),
    db:       AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Span)
        .where(
            Span.trace_id == trace_id,
            Span.project_id == project.id,               
        )
        .order_by(Span.timestamp.asc())
    )
    spans = result.scalars().all()

    if not spans:
        raise HTTPException(404, f"Trace '{trace_id}' not found")

    first_ts    = spans[0].timestamp
    total_ms    = sum(s.duration_ms for s in spans)

    return {
        "trace_id":  trace_id,
        "total_ms":  round(total_ms, 1),
        "span_count": len(spans),
        "spans": [
            {
                "name":        s.name,
                "duration_ms": round(s.duration_ms, 1),
                "offset_ms":   round((s.timestamp - first_ts) * 1000, 1),
                "status":      s.status,
                "score":       s.judge_score,
                "input":       s.input[:200],
                "output":      s.output[:200],
                "error":       s.error[:200] if s.error else None,
                "metadata":    s.span_metadata,
            }
            for s in spans
        ]
    }


@router.get("/project/{project_id}")
async def get_project_spans(
    project_id: str,
    limit:      int   = 50,
    offset:     int   = 0,
    min_score:  Optional[float] = None,
    project: Project = Depends(get_current_project),
    db:         AsyncSession = Depends(get_db)
):
    if project_id != project.id:
        raise HTTPException(404, "Project not found")

    limit  = max(1, min(limit, 200))
    offset = max(0, offset)
    query = select(Span).where(Span.project_id == project.id)

    if min_score is not None:
        # despite the name, returns spans scoring AT OR BELOW this value
        # (used to find failures); unscored spans (NULL) are excluded.
        query = query.where(Span.judge_score <= min_score, Span.judge_score >= 0)

    query  = query.order_by(Span.timestamp.desc()).limit(limit).offset(offset)
    result = await db.execute(query)
    spans  = result.scalars().all()

    return {
        "spans": [
            {
                "id":          s.id,
                "span_id":     s.span_id,
                "trace_id":    s.trace_id,
                "name":        s.name,
                "score":       s.judge_score,
                "human_score": ((s.span_metadata or {}).get("human") or {}).get("score"),
                "judge_reason": ((s.span_metadata or {}).get("judge") or {}).get("reason") or "",
                "status":      s.status,
                "duration_ms": s.duration_ms,
                "timestamp":   s.timestamp,
                "input":       s.input[:100],
                "output":      s.output[:100],
                "has_error":   bool(s.error),
            }
            for s in spans
        ],
        "count":  len(spans),
        "offset": offset,
    }