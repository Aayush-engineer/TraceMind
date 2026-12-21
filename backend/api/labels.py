"""Human labels on traces, and how well the LLM judge agrees with them.

LLM-as-judge scores are only trustworthy once checked against people. Label a
few dozen traces (thumbs or a 0-10 score) and GET /api/labels/judge-agreement
reports agreement, correlation and a confidence interval for the judge's bias.
Labels live in span metadata under "human", so no migration is needed.
"""
import math
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth import get_current_project
from ..db.database import get_db
from ..db.models import Project, Span

router = APIRouter(dependencies=[Depends(get_current_project)])

PASS_THRESHOLD = 7.0          # judge/human score at or above this counts as "good"
MAX_SPANS_SCANNED = 5000


class LabelRequest(BaseModel):
    label: Optional[str] = Field(None, description="'good' or 'bad' (thumbs)")
    score: Optional[float] = Field(None, ge=0, le=10, description="0-10; overrides label")
    note:  str = Field("", max_length=1000)


def _human_score(req: LabelRequest) -> float:
    if req.score is not None:
        return float(req.score)
    if req.label:
        lab = req.label.strip().lower()
        if lab in ("good", "up", "thumbs_up", "pass"):
            return 10.0
        if lab in ("bad", "down", "thumbs_down", "fail"):
            return 0.0
    raise HTTPException(422, "Send score (0-10) or label ('good'/'bad')")


@router.post("/span/{span_id}")
async def label_span(span_id: str, req: LabelRequest,
                     project: Project = Depends(get_current_project),
                     db: AsyncSession = Depends(get_db)):
    score = _human_score(req)
    span = (await db.execute(
        select(Span).where(or_(Span.span_id == span_id, Span.id == span_id), Span.project_id == project.id)
    )).scalar_one_or_none()
    if not span:
        raise HTTPException(404, "Span not found")
    meta = dict(span.span_metadata or {})
    meta["human"] = {"score": score, "note": req.note, "at": time.time()}
    span.span_metadata = meta               # reassign so SQLAlchemy sees the JSON change
    await db.commit()
    scored = span.judge_score is not None and span.judge_score >= 0
    return {"span_id": span_id, "human_score": score, "judge_score": span.judge_score,
            # unscored spans (errors, backlog) only count once the judge has scored them
            "counts_toward_agreement": scored}


@router.delete("/span/{span_id}")
async def unlabel_span(span_id: str,
                       project: Project = Depends(get_current_project),
                       db: AsyncSession = Depends(get_db)):
    span = (await db.execute(
        select(Span).where(or_(Span.span_id == span_id, Span.id == span_id), Span.project_id == project.id)
    )).scalar_one_or_none()
    if not span:
        raise HTTPException(404, "Span not found")
    meta = dict(span.span_metadata or {})
    meta.pop("human", None)
    span.span_metadata = meta
    await db.commit()
    return {"span_id": span_id, "human_score": None}


def agreement_stats(pairs: list[tuple[float, float]]) -> dict:
    """pairs = [(judge, human)]. Pure function so it is easy to test."""
    n = len(pairs)
    if n == 0:
        return {"n": 0}
    diffs = [j - h for j, h in pairs]
    mean_diff = sum(diffs) / n
    out = {
        "n": n,
        "mean_abs_error": round(sum(abs(d) for d in diffs) / n, 3),
        "within_2_points": round(sum(1 for d in diffs if abs(d) <= 2) / n, 3),
        "judge_bias": round(mean_diff, 3),      # >0: judge is more generous than people
    }
    if n >= 2:
        sd = math.sqrt(sum((d - mean_diff) ** 2 for d in diffs) / (n - 1))
        half = 1.96 * sd / math.sqrt(n)
        out["judge_bias_ci95"] = [round(mean_diff - half, 3), round(mean_diff + half, 3)]

        js, hs = [p[0] for p in pairs], [p[1] for p in pairs]
        mj, mh = sum(js) / n, sum(hs) / n
        cov = sum((a - mj) * (b - mh) for a, b in pairs)
        vj = sum((a - mj) ** 2 for a in js)
        vh = sum((b - mh) ** 2 for b in hs)
        out["correlation"] = round(cov / math.sqrt(vj * vh), 3) if vj > 0 and vh > 0 else None

    # pass/fail agreement and Cohen's kappa
    jp = [j >= PASS_THRESHOLD for j, _ in pairs]
    hp = [h >= PASS_THRESHOLD for _, h in pairs]
    observed = sum(1 for a, b in zip(jp, hp) if a == b) / n
    pj, ph = sum(jp) / n, sum(hp) / n
    expected = pj * ph + (1 - pj) * (1 - ph)
    out["pass_fail_agreement"] = round(observed, 3)
    out["cohens_kappa"] = round((observed - expected) / (1 - expected), 3) if expected < 1 else None
    out["pass_threshold"] = PASS_THRESHOLD

    if n < 30:
        verdict = "too_few_labels"
    elif out["cohens_kappa"] is not None and out["cohens_kappa"] >= 0.61 and abs(mean_diff) < 1.0:
        verdict = "trustworthy"
    else:
        verdict = "needs_attention"
    out["verdict"] = verdict
    out["advice"] = {
        "too_few_labels": "Label at least 30 traces for a stable estimate.",
        "trustworthy": "Judge agrees with your labels well enough to gate on.",
        "needs_attention": "Judge and people disagree: tighten the judging criteria or change the judge model.",
    }[verdict]
    return out


@router.get("/judge-agreement")
async def judge_agreement(project: Project = Depends(get_current_project),
                          db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(Span).where(Span.project_id == project.id, Span.judge_score.is_not(None),
                           Span.judge_score >= 0)
        .order_by(Span.timestamp.desc()).limit(MAX_SPANS_SCANNED)
    )).scalars().all()
    pairs = []
    for s in rows:
        h = (s.span_metadata or {}).get("human")
        if isinstance(h, dict) and isinstance(h.get("score"), (int, float)):
            pairs.append((float(s.judge_score), float(h["score"])))
    return agreement_stats(pairs)


@router.get("/disagreements")
async def disagreements(min_gap: float = 2.0, limit: int = 10,
                        project: Project = Depends(get_current_project),
                        db: AsyncSession = Depends(get_db)):
    """The traces where you and the judge disagree most, biggest gap first.

    A thumbs label is 0 or 10, so a gap alone would flag a judge 7.5 against your 👍 as "too
    harsh" when you both call it good. A disagreement therefore needs the pass/fail call to
    flip, unless you gave an explicit 0-10 score, in which case a gap of `min_gap` points counts.

    These are where a team learns what the judge gets wrong: each row carries the judge's
    one-sentence reason (for traces scored since reasons were stored), your note, and whether
    the judge was too generous (scored higher than you) or too harsh.
    """
    min_gap = max(0.5, min(min_gap, 10.0))
    limit = max(1, min(limit, 50))
    rows = (await db.execute(
        select(Span).where(Span.project_id == project.id, Span.judge_score.is_not(None),
                           Span.judge_score >= 0)
        .order_by(Span.timestamp.desc()).limit(MAX_SPANS_SCANNED)
    )).scalars().all()
    found, labelled = [], 0
    for sp in rows:
        meta = sp.span_metadata or {}
        h = meta.get("human")
        if not (isinstance(h, dict) and isinstance(h.get("score"), (int, float))):
            continue
        labelled += 1
        gap = float(sp.judge_score) - float(h["score"])
        flip = (sp.judge_score >= PASS_THRESHOLD) != (h["score"] >= PASS_THRESHOLD)
        thumb = float(h["score"]) in (0.0, 10.0)
        if abs(gap) < min_gap or (thumb and not flip):
            continue
        found.append({
            "id": sp.id, "span_id": sp.span_id, "trace_id": sp.trace_id, "name": sp.name,
            "input": (sp.input or "")[:400], "output": (sp.output or "")[:600],
            "judge_score": float(sp.judge_score), "human_score": float(h["score"]),
            "gap": round(gap, 1),
            "direction": "generous" if gap > 0 else "harsh",       # judge vs you
            "pass_fail_flip": flip,
            "judge_reason": ((meta.get("judge") or {}).get("reason") or ""),
            "note": h.get("note") or "", "timestamp": sp.timestamp,
        })
    found.sort(key=lambda r: (-abs(r["gap"]), -(r["timestamp"] or 0)))
    return {"labelled": labelled, "disagreements": len(found), "min_gap": min_gap, "items": found[:limit]}
