import os
import secrets
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel
from typing import Optional
from ..core.auth import get_current_project
from ..core.limiter import limiter
from ..core.url_safety import validate_outbound_url, UnsafeURL

from ..db.database import get_db
from ..db.models import Project

router = APIRouter()


class CreateProjectRequest(BaseModel):
    name:        str
    description: Optional[str] = ""


class WebhookRequest(BaseModel):
    webhook_url: Optional[str] = None   # null/"" clears it


@router.post("", status_code=201)
@limiter.limit(lambda: os.getenv("PROJECT_CREATE_LIMIT", "10/hour"))
async def create_project(request: Request, req: CreateProjectRequest, db: AsyncSession = Depends(get_db)):
    existing = await db.execute(select(Project).where(Project.name == req.name))
    if existing.scalar_one_or_none():
        raise HTTPException(400, f"Project '{req.name}' already exists")

    project = Project(
        name        = req.name,
        description = req.description or "",
        api_key     = f"ef_live_{secrets.token_urlsafe(32)}"
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)

    return {
        "id":      project.id,
        "name":    project.name,
        "api_key": project.api_key,   
        "message": "Save this API key — it won't be shown again"
    }


@router.get("")
async def list_projects(
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
):
    return {
        "projects": [
            {
                "id":          project.id,
                "name":        project.name,
                "description": project.description,
                "created_at":  project.created_at.isoformat() if project.created_at else None,
            }
        ]
    }


@router.get("/{project_id}")
async def get_project(
    project_id: str,
    project:    Project = Depends(get_current_project),
    db:         AsyncSession = Depends(get_db),
):
    if project_id != project.id:
        raise HTTPException(404, "Project not found")

    return {
        "id":          project.id,
        "name":        project.name,
        "description": project.description,
        "created_at":  project.created_at.isoformat() if project.created_at else None,
    }


@router.delete("/{project_id}")
async def delete_project(
    project_id: str,
    project:    Project = Depends(get_current_project),
    db:         AsyncSession = Depends(get_db),
):
    if project_id != project.id:
        raise HTTPException(404, "Project not found")

    await db.delete(project)
    await db.commit()


@router.put("/{project_id}/webhook")
async def set_alert_webhook(
    project_id: str,
    body:       WebhookRequest,
    project:    Project = Depends(get_current_project),
    db:         AsyncSession = Depends(get_db),
):
    """Where regression alerts are delivered (Slack incoming webhook or any HTTP endpoint)."""
    if project_id != project.id:
        raise HTTPException(404, "Project not found")
    url = (body.webhook_url or "").strip()
    if url:
        try:
            validate_outbound_url(url)
        except UnsafeURL as exc:
            raise HTTPException(400, f"Invalid webhook_url: {exc}")
    project.webhook_url = url or None
    await db.commit()
    return {"project_id": project.id, "webhook_url_set": bool(url)}
