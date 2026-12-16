from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from pydantic import BaseModel
from typing import List, Optional
import json

from ..db.database import get_db
from ..db.models import Dataset, DatasetExample, Project
from ..core.auth import get_current_project

router = APIRouter(dependencies=[Depends(get_current_project)])


class ExampleInput(BaseModel):
    input:    str
    expected: Optional[str] = ""
    criteria: Optional[List[str]] = []
    category: Optional[str] = "general"
    tags:     Optional[List[str]] = []
    metadata: Optional[dict] = {}


class CreateDatasetRequest(BaseModel):
    name:        str
    project:     Optional[str] = None   
    description: Optional[str] = ""
    examples:    Optional[List[ExampleInput]] = []


@router.post("", status_code=201)
async def create_or_update_dataset(
    req: CreateDatasetRequest,
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
):
    # The API key already identifies the project. If the caller also sent
    # a project name/id in the body, it must match the authenticated
    # project — never trust the body to pick an arbitrary target.
    if req.project and req.project not in (project.name, project.id):
        raise HTTPException(403, "project in request body does not match authenticated project")

    ds_result = await db.execute(
        select(Dataset).where(
            Dataset.name == req.name,
            Dataset.project_id == project.id
        )
    )
    dataset = ds_result.scalar_one_or_none()

    if not dataset:
        dataset = Dataset(
            project_id  = project.id,
            name        = req.name,
            description = req.description or ""
        )
        db.add(dataset)
        await db.flush()   

    added = 0
    for ex in req.examples:
        example = DatasetExample(
            dataset_id = dataset.id,
            input      = ex.input,
            expected   = ex.expected or "",
            criteria   = ex.criteria or [],
            category   = ex.category or "general",
            tags       = ex.tags or [],
        )
        db.add(example)
        added += 1

    await db.commit()
    await db.refresh(dataset)

    return {
        "dataset_id":    dataset.id,
        "name":          dataset.name,
        "examples_added": added,
        "message":       f"Dataset '{dataset.name}' ready"
    }


class FromTracesRequest(BaseModel):
    name:         str = "regression"
    span_ids:     List[str] = []
    human_labels: bool = False                # every trace you labelled good/bad
    max_score:    Optional[float] = None      # plus judge-scored traces at or below this
    limit:        int = 100


@router.post("/from-traces", status_code=201)
async def dataset_from_traces(
    req: FromTracesRequest,
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
):
    """Turn real production traces into a regression dataset.

    Traces you labelled bad (or the judge scored low) become test inputs that the
    next version of your app must handle; traces you labelled good become golden
    examples (their output is the expected answer) so fixes don't break what works.
    Inputs already in the dataset are skipped."""
    from ..db.models import Span
    limit = max(1, min(req.limit, 500))
    if not (req.span_ids or req.human_labels or req.max_score is not None):
        raise HTTPException(422, "Choose traces: span_ids, human_labels=true or max_score")

    picked: dict[str, Span] = {}
    if req.span_ids:
        rows = (await db.execute(
            select(Span).where(Span.project_id == project.id,
                               (Span.id.in_(req.span_ids)) | (Span.span_id.in_(req.span_ids)))
        )).scalars().all()
        picked.update({s.id: s for s in rows})
    if req.human_labels or req.max_score is not None:
        q = select(Span).where(Span.project_id == project.id).order_by(Span.timestamp.desc()).limit(5000)
        for s in (await db.execute(q)).scalars().all():
            human = ((s.span_metadata or {}).get("human") or {}).get("score")
            low = (req.max_score is not None and s.judge_score is not None
                   and 0 <= s.judge_score <= req.max_score and human is None)
            if (req.human_labels and human is not None) or low:
                picked.setdefault(s.id, s)

    dataset = (await db.execute(
        select(Dataset).where(Dataset.name == req.name, Dataset.project_id == project.id)
    )).scalar_one_or_none()
    if not dataset:
        dataset = Dataset(project_id=project.id, name=req.name,
                          description="Regression set built from production traces")
        db.add(dataset)
        await db.flush()
    existing = {
        (i or "").strip() for (i,) in (await db.execute(
            select(DatasetExample.input).where(DatasetExample.dataset_id == dataset.id)
        )).all()
    }

    added = skipped = 0
    for s in sorted(picked.values(), key=lambda x: x.timestamp, reverse=True):
        text = (s.input or "").strip()
        if not text or text in existing:
            skipped += 1
            continue
        if added >= limit:
            break
        human = (s.span_metadata or {}).get("human") or {}
        good = human.get("score") is not None and human["score"] >= 7
        db.add(DatasetExample(
            dataset_id = dataset.id,
            input      = s.input,
            expected   = s.output if good else "",
            criteria   = [],
            category   = "regression",
            tags       = ["from-trace", "golden" if good else "failure"],
            verified   = human.get("score") is not None,
            source     = "production",
            notes      = (human.get("note") or
                          (f"judge score {s.judge_score:.1f}" if s.judge_score is not None else "")),
        ))
        existing.add(text)
        added += 1
    await db.commit()

    total = (await db.execute(
        select(func.count()).where(DatasetExample.dataset_id == dataset.id)
    )).scalar() or 0
    return {"dataset_id": dataset.id, "name": dataset.name, "added": added,
            "skipped_duplicates": skipped, "total_examples": total}


@router.get("")
async def list_datasets(
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
):
    query = select(Dataset).where(Dataset.project_id == project.id)
    result = await db.execute(query.order_by(Dataset.created_at.desc()))
    datasets = result.scalars().all()

    out = []
    for ds in datasets:
        count_result = await db.execute(
            select(func.count()).where(DatasetExample.dataset_id == ds.id)
        )
        count = count_result.scalar() or 0
        out.append({
            "id":            ds.id,
            "name":          ds.name,
            "description":   ds.description,
            "example_count": count,
            "created_at":    ds.created_at.isoformat() if ds.created_at else None
        })

    return {"datasets": out}


@router.get("/{dataset_id}")
async def get_dataset(dataset_id: str, project: Project = Depends(get_current_project), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.project_id == project.id,
        )
    )
    dataset = result.scalar_one_or_none()
    if not dataset:
        raise HTTPException(404, "Dataset not found")

    examples_result = await db.execute(
        select(DatasetExample).where(DatasetExample.dataset_id == dataset_id)
    )
    examples = examples_result.scalars().all()

    return {
        "id":          dataset.id,
        "name":        dataset.name,
        "description": dataset.description,
        "examples": [
            {
                "id":       e.id,
                "input":    e.input,
                "expected": e.expected,
                "criteria": e.criteria,
                "category": e.category,
            }
            for e in examples
        ]
    }


@router.delete("/{dataset_id}", status_code=204)
async def delete_dataset(dataset_id: str, project: Project = Depends(get_current_project), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.project_id == project.id,             
        )
    )
    dataset = result.scalar_one_or_none()
    if not dataset:
        raise HTTPException(404, "Dataset not found")
    await db.delete(dataset)
    await db.commit()