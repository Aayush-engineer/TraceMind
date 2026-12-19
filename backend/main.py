import os
from dotenv import load_dotenv

load_dotenv() 

import asyncio
import logging
from contextlib         import asynccontextmanager
from fastapi            import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from backend.core.logging_middleware import configure_logging, RequestLoggingMiddleware
from backend.api.eval_templates import router as templates_router
from backend.api.admin import router as admin_router
from .db.database       import init_db
from .api               import traces, evals, datasets, projects, alerts, metrics, agent, prompts
from .worker.eval_worker import EvalWorker
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from .core.limiter import limiter, rate_limit_exceeded_handler
from .core.llm import LLMUnavailableError
from fastapi.responses import JSONResponse
from .api import hallucination
from .api import ab_testing, replay
from .api import otlp
from .api import labels


logging.basicConfig(
    level   = logging.INFO,
    format  = "%(asctime)s  %(name)s  %(levelname)s  %(message)s"
)
logger = logging.getLogger(__name__)


from .core.ws import manager


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("TraceMind starting up...")
    await init_db()

    from .db.database import get_sync_db
    from .db.models import EvalRun, AgentRun
    import asyncio as _asyncio

    def _reconcile_orphaned_runs():
        db = get_sync_db()
        try:
            n1 = db.query(EvalRun).filter(EvalRun.status == "running").update(
                {"status": "failed"}, synchronize_session=False
            )
            n2 = db.query(AgentRun).filter(AgentRun.status == "running").update(
                {"status": "failed", "error": "Orphaned by server restart"},
                synchronize_session=False
            )
            db.commit()
            if n1 or n2:
                logger.warning(
                    "Startup reconciliation: marked %d eval run(s) and %d agent run(s) "
                    "as failed (orphaned by previous unclean shutdown)", n1, n2
                )
        finally:
            db.close()

    loop = _asyncio.get_event_loop()
    await loop.run_in_executor(None, _reconcile_orphaned_runs)

    worker = EvalWorker()
    worker.ws_manager = manager
    worker_task = asyncio.create_task(worker.run())

    logger.info("TraceMind ready")
    logger.warning(
        "Running in single-instance mode: WebSocket broadcast state "
        "(ConnectionManager) is process-local and will not work correctly "
        "if scaled to multiple workers/instances without a shared pub-sub "
        "layer (e.g. Redis). This is a known, intentional constraint."
    )
    yield

    logger.info("TraceMind shutting down...")
    await worker.stop()
    worker_task.cancel()
    try:
        await worker_task
    except asyncio.CancelledError:
        pass



app = FastAPI(
    title       = "TraceMind",
    description = "AI Evaluation-as-a-Service — know if your LLM app is working",
    version     = "0.1.0",
    lifespan    = lifespan
)

configure_logging()
app.add_middleware(RequestLoggingMiddleware)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)


@app.exception_handler(LLMUnavailableError)
async def llm_unavailable_handler(request, exc: LLMUnavailableError):
    """A judge-model problem is not a server bug: say what to check instead of a bare 500."""
    logger.warning("LLM unavailable on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "The judge model is unreachable or rejected the request. "
                           "Check your LLM API key (GROQ_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY) "
                           "and network access, then retry."},
    )


origins = [
    "http://localhost:3000",
    "http://localhost:5173",
    "https://tracemind.vercel.app",
    "https://tracemind-1kf0h2tak-aayush-s-projects.vercel.app",
    os.getenv("FRONTEND_URL", ""),
]
origins += [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",")]
origins = sorted({o for o in origins if o})

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(traces.router,   prefix="/api/traces",   tags=["traces"])
# OTLP/HTTP ingest: exporters append /v1/traces to OTEL_EXPORTER_OTLP_ENDPOINT, so
# both http://host:8000 and http://host:8000/api/otlp work as the endpoint.
app.include_router(otlp.router,                              tags=["otlp"])
app.include_router(labels.router,   prefix="/api/labels",   tags=["labels"])
app.include_router(otlp.router,     prefix="/api/otlp",     tags=["otlp"], include_in_schema=False)
app.include_router(evals.router,    prefix="/api/evals",    tags=["evals"])
app.include_router(datasets.router, prefix="/api/datasets", tags=["datasets"])
app.include_router(projects.router, prefix="/api/projects", tags=["projects"])
app.include_router(alerts.router,   prefix="/api/alerts",   tags=["alerts"])
app.include_router(metrics.router,  prefix="/api/metrics",  tags=["metrics"])
app.include_router(agent.router,    prefix="/api/agent",    tags=["agent"])
app.include_router(prompts.router)
app.include_router(hallucination.router, prefix="/api/hallucination", tags=["hallucination"])
app.include_router(ab_testing.router, prefix="/api/ab", tags=["ab-testing"])
app.include_router(replay.router,     prefix="/api/replay", tags=["replay"])
app.include_router(templates_router, prefix="/api")
app.include_router(admin_router,     prefix="/api")

@app.websocket("/ws/{project_id}")
async def websocket_endpoint(ws: WebSocket, project_id: str):
    # Browsers cannot set headers on WebSocket, so the API key travels as ?token=.
    from sqlalchemy import select
    from .db.database import AsyncSessionLocal
    from .db.models   import Project

    token = ws.query_params.get("token", "").strip()
    project = None
    if token.startswith("ef_live_"):
        async with AsyncSessionLocal() as db:
            project = (await db.execute(
                select(Project).where(Project.api_key == token)
            )).scalar_one_or_none()
    if project is None or project.id != project_id:
        await ws.close(code=1008)   # policy violation
        return

    await manager.connect(project_id, ws)

    try:
        await _push_metrics_update(project_id, ws)

        while True:
            await asyncio.sleep(30)
            try:
                await ws.send_text('{"type":"ping"}')
            except Exception:
                break

    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(project_id, ws)


async def _push_metrics_update(project_id: str, ws: WebSocket):
    import time
    from sqlalchemy import func, and_, select
    from .db.database import AsyncSessionLocal
    from .db.models   import Span

    try:
        async with AsyncSessionLocal() as db:
            since = time.time() - 86400

            result = await db.execute(
                select(
                    func.avg(Span.judge_score).label("avg_score"),
                    func.count(Span.id).label("total"),
                ).where(
                    and_(
                        Span.project_id  == project_id,
                        Span.timestamp   >= since,
                        Span.judge_score >= 0,
                    )
                )
            )
            row = result.one()

            await ws.send_text(__import__("json").dumps({
                "type": "metrics_update",
                "stats": {
                    "avg_score":   round(float(row.avg_score  or 0), 2),
                    "total_calls": row.total or 0,
                    "pass_rate":   0,
                }
            }))
    except Exception:
        pass  


@app.get("/health")
async def health():
    return {"status": "healthy", "version": "0.1.0"}