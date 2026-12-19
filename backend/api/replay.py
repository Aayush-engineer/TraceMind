"""Replay production traces on a candidate model: "is it safe to switch?"

Runs are stored in the existing `ab_test_runs` table (dataset_name starts with
"replay:"), so no database migration is needed.
"""
import os
import time
import uuid
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.database import get_db, get_sync_db
from ..db.models import Project, ABTestRun, Span
from ..core.auth import get_current_project
from ..core.limiter import limiter
from ..core import replay as engine
from ..core.llm import provider_available

router = APIRouter(dependencies=[Depends(get_current_project)])

PREFIX = "replay:"
MAX_SAMPLES = 50
STALE_AFTER = 30 * 60          # a "running" replay older than this was interrupted
_progress: dict[str, tuple[int, int]] = {}


class ReplayRequest(BaseModel):
    model:          str = Field(..., description="Candidate as provider/model, e.g. groq/openai/gpt-oss-20b")
    samples:        int = Field(30, ge=1, le=MAX_SAMPLES)
    since_hours:    int = Field(168, ge=1, le=24 * 90)
    span_name:      Optional[str] = Field(None, description="Only replay spans with this name")
    system:         str = Field("", max_length=8000, description="System prompt to use for every trace. Overrides one recorded by the SDK; leave empty to use the recorded one")
    judge_criteria: List[str] = ["accurate", "helpful"]


def _check_model(spec: str) -> None:
    provider, _ = engine.parse_model(spec)
    if provider is None:
        raise HTTPException(
            422, "Use provider/model, for example groq/openai/gpt-oss-20b, "
                 "anthropic/claude-haiku-5-5 or openai/gpt-4o-mini")
    if not provider_available(provider):
        raise HTTPException(
            400, f"No API key for '{provider}' is configured on this server "
                 f"(set {provider.upper()}_API_KEY), so it cannot run the candidate model")


@router.post("/run")
@limiter.limit(os.getenv("REPLAY_RATE_LIMIT", "3/minute"))
async def start_replay(
    request: Request, req: ReplayRequest, bg: BackgroundTasks,
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
):
    _check_model(req.model)
    since = time.time() - req.since_hours * 3600
    q = select(Span).where(Span.project_id == project.id, Span.timestamp >= since,
                           Span.status == "success", Span.input != "", Span.output != "")
    if req.span_name:
        q = q.where(Span.name == req.span_name)
    rows = (await db.execute(q.order_by(Span.timestamp.desc()).limit(1000))).scalars().all()
    run_id = f"rp_{uuid.uuid4().hex[:10]}"
    samples = engine.pick_sample(
        [engine.Sample(r.span_id, r.input, r.output, r.duration_ms or 0.0, r.cost_usd or 0.0, r.tokens_in or 0,
                       (r.span_metadata or {}).get("conversation"))
         for r in rows], req.samples, seed=run_id)
    if not samples:
        raise HTTPException(
            404, f"No successful traces with an input and output in the last {req.since_hours} hours"
                 + (f" named '{req.span_name}'" if req.span_name else ""))

    db.add(ABTestRun(
        id=run_id, project_id=project.id, name=f"replay {req.model}", status="running",
        dataset_name=f"{PREFIX}last {req.since_hours}h", prompt_a="original", prompt_b=req.model,
        criteria_json=req.judge_criteria, result_json={"model": req.model, "total": len(samples)},
    ))
    await db.commit()
    _progress[run_id] = (0, len(samples))
    bg.add_task(_run_background, run_id, req, samples)
    return {"replay_id": run_id, "status": "running", "total": len(samples),
            "poll_url": f"/api/replay/{run_id}"}


async def _run_background(run_id: str, req: ReplayRequest, samples: list):
    def progress(done: int, total: int) -> None:
        _progress[run_id] = (done, total)

    try:
        report = await engine.run_replay(
            samples, model_spec=req.model, system=req.system,
            criteria=req.judge_criteria, on_progress=progress)
        status, result = "completed", report
    except Exception as exc:
        status, result = "failed", {"model": req.model, "error": str(exc)[:500]}

    db = get_sync_db()
    try:
        run = db.query(ABTestRun).filter_by(id=run_id).first()
        run.status, run.result_json, run.completed_at = status, result, time.time()
        if status == "completed":
            s = result["summary"]
            run.pass_rate_a, run.pass_rate_b = s["pass_rate_orig"], s["pass_rate_cand"]
            run.avg_score_a, run.avg_score_b = s["avg_orig"], s["avg_cand"]
            run.effect_size = s["mean_diff"]
        db.commit()
    finally:
        db.close()
        _progress.pop(run_id, None)


def _view(run: ABTestRun) -> dict:
    status = run.status
    result = run.result_json or {}
    if status == "running" and time.time() - (run.created_at or 0) > STALE_AFTER:
        status, result = "failed", {**result, "error": "The server restarted or the run took too long"}
    done, total = _progress.get(run.id, (None, result.get("total")))
    return {"replay_id": run.id, "status": status, "model": result.get("model") or run.prompt_b,
            "window": run.dataset_name[len(PREFIX):], "progress": {"done": done, "total": total},
            "created_at": run.created_at, "report": result if status == "completed" else None,
            "error": result.get("error") if status == "failed" else None}


@router.get("/{replay_id}")
async def get_replay(replay_id: str, project: Project = Depends(get_current_project),
                     db: AsyncSession = Depends(get_db)):
    run = (await db.execute(select(ABTestRun).where(
        ABTestRun.id == replay_id, ABTestRun.project_id == project.id,
        ABTestRun.dataset_name.like(f"{PREFIX}%")))).scalar_one_or_none()
    if not run:
        raise HTTPException(404, f"Replay '{replay_id}' not found")
    return _view(run)


@router.get("")
async def list_replays(project: Project = Depends(get_current_project), db: AsyncSession = Depends(get_db)):
    runs = (await db.execute(select(ABTestRun).where(
        ABTestRun.project_id == project.id, ABTestRun.dataset_name.like(f"{PREFIX}%"))
        .order_by(ABTestRun.created_at.desc()).limit(20))).scalars().all()
    out = []
    for r in runs:
        v = _view(r)
        rep = v["report"] or {}
        out.append({"replay_id": v["replay_id"], "status": v["status"], "model": v["model"],
                    "window": v["window"], "created_at": v["created_at"],
                    "verdict": (rep.get("verdict") or {}).get("status"),
                    "mean_diff": (rep.get("summary") or {}).get("mean_diff")})
    return {"replays": out}
