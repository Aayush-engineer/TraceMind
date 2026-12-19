from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, case
from typing import Optional
import time
from datetime import datetime, timedelta

from ..db.database import get_db
from ..db.models import Span, EvalRun, Project
from ..core.auth import get_current_project
from ..core.cost_tracker import get_cost_summary

router = APIRouter(dependencies=[Depends(get_current_project)])


@router.get("/{project_id}/summary")
async def get_summary(project_id: str, project: Project = Depends(get_current_project), db: AsyncSession = Depends(get_db)):
    
    if project_id != project.id:
        raise HTTPException(404, "Project not found")
    proj = await db.execute(select(Project).where(Project.id == project_id))
    if not proj.scalar_one_or_none():
        raise HTTPException(404, "Project not found")

    # Try last 24h first; widen to 30 days, then all-time, if there is no data.
    # Spans scored -1 (judge failed) are excluded from every figure.
    for window in [86400, 86400 * 30, None]:
        where_clauses = [Span.project_id == project_id, Span.judge_score >= 0]
        if window is not None:
            where_clauses.append(Span.timestamp >= time.time() - window)

        stats = await db.execute(
            select(
                func.count(Span.id).label("total_calls"),
                func.avg(Span.judge_score).label("avg_score"),
                func.sum(Span.cost_usd).label("total_cost"),
                func.sum(case((Span.judge_score >= 7.0, 1), else_=0)).label("passed"),
            ).where(and_(*where_clauses))
        )
        row = stats.one()
        if (row.total_calls or 0) > 0:
            break

    total_calls = row.total_calls or 0
    avg_score   = round(float(row.avg_score  or 0), 2)
    total_cost  = round(float(row.total_cost or 0), 4)
    pass_rate   = round((row.passed or 0) / total_calls, 3) if total_calls else 0.0

    cost_summary = await get_cost_summary(db, project_id, days=1)

    return {
        "avg_score":       avg_score,
        "pass_rate":       pass_rate,
        "total_calls":     total_calls,
        "cost":            cost_summary["total_usd"] or total_cost,
        "cost_by_model":   cost_summary["by_model"],
        "top_cost_driver": cost_summary["top_cost_driver"],
    }


@router.get("/{project_id}")
async def get_metrics(project_id: str, hours: int = 24, project: Project = Depends(get_current_project), db: AsyncSession = Depends(get_db)):
    if project_id != project.id:
        raise HTTPException(404, "Project not found")
    hours = max(1, min(hours, 24 * 14))   # unbounded values used to fan out into thousands of queries

    # Span.timestamp is epoch seconds (timezone-free). Do not go through a naive
    # datetime.utcnow().timestamp(): that reads the UTC clock as LOCAL time and shifts
    # the whole chart by the server's UTC offset (5.5 hours in India), hiding the newest hours.
    since_ts   = time.time() - hours * 3600
    since      = datetime.utcfromtimestamp(since_ts)       # only used for the hour labels
    bucket     = func.floor((Span.timestamp - since_ts) / 3600.0)
    scored     = Span.judge_score >= 0

    rows = (await db.execute(
        select(
            bucket.label("b"),
            func.count(Span.id).label("call_count"),
            func.avg(case((scored, Span.judge_score))).label("avg_score"),
            func.sum(case((Span.judge_score >= 7.0, 1), else_=0)).label("passed"),
            func.sum(case((scored, 1), else_=0)).label("n_scored"),
        ).where(and_(
            Span.project_id == project_id,
            Span.timestamp  >= since_ts,
        )).group_by(bucket)
    )).all()
    by_bucket = {int(r.b): r for r in rows if r.b is not None}

    points = []
    for i in range(hours):
        r = by_bucket.get(i)
        hour_start = since + timedelta(hours=i)
        n_scored   = int(r.n_scored or 0) if r else 0
        points.append({
            "hour":       hour_start.strftime("%H:%M") if hours <= 48 else hour_start.strftime("%m-%d %H:%M"),
            "avg_score":  round(float(r.avg_score or 0), 2) if r else 0,
            "pass_rate":  round((r.passed or 0) / n_scored, 3) if n_scored else 0,
            "call_count": int(r.call_count or 0) if r else 0,
        })

    return {"points": points, "hours": hours}


@router.get("/{project_id}/evals")
async def get_eval_history(
    project_id: str,
    limit: int = 10,
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db)
):
    if project_id != project.id:
        raise HTTPException(404, "Project not found")

    result = await db.execute(
        select(EvalRun)
        .where(EvalRun.project_id == project_id)
        .order_by(EvalRun.created_at.desc())
        .limit(max(1, min(limit, 100)))
    )
    runs = result.scalars().all()

    return {
        "runs": [
            {
                "run_id":     r.id,
                "name":       r.name,
                "pass_rate":  r.pass_rate,
                "avg_score":  r.avg_score,
                "status":     r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in runs
        ]
    }