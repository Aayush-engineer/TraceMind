import asyncio
import logging
import time
import re
from datetime import datetime
from typing import Optional

from ..db.database      import get_sync_db
from ..db.models        import EvalRun, Span, Alert
from ..core.regression_detector import RegressionDetector
from ..worker.retention import run_retention_cleanup_sync

logger   = logging.getLogger(__name__)
detector = RegressionDetector()


class EvalWorker:

    POLL_INTERVAL       = 30
    SCORE_BATCH_SIZE    = 20
    MAX_RETRIES         = 3
    ALERT_COOLDOWN_S    = 6 * 3600   # don't re-fire the same alert type for a project

    def __init__(self):
        self._running  = False
        self._task     = None
        self._last_retention_run: float = 0.0
        self.ws_manager = None
        self._score_failures: dict[str, int] = {}

    async def _broadcast(self, project_id: str, message: dict):
        if self.ws_manager:
            await self.ws_manager.broadcast(project_id, message)

    async def run(self):
        self._running = True
        logger.info("EvalWorker started")

        while self._running:
            backlog = False
            try:
                backlog = await self._tick()
            except Exception:
                logger.exception("EvalWorker tick failed")

            # A full scoring batch means there is more waiting: keep draining
            # instead of idling for POLL_INTERVAL between batches.
            await asyncio.sleep(1 if backlog else self.POLL_INTERVAL)

    async def stop(self):
        self._running = False
        logger.info("EvalWorker stopped")


    async def _tick(self) -> bool:
        await self._process_pending_runs()
        scored = await self._score_unscored_spans()
        await self._check_regressions()
        await self._process_webhook_retries()

        now = time.time()
        if now - self._last_retention_run > 86400:
            logger.info("Running nightly retention cleanup...")
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._run_retention)
            self._last_retention_run = now
        return scored >= self.SCORE_BATCH_SIZE

    @staticmethod
    def _run_retention():
        db = get_sync_db()
        try:
            run_retention_cleanup_sync(db)
        finally:
            db.close()

    async def _process_webhook_retries(self):
        from ..core.webhook_delivery import process_pending_deliveries_sync
        loop = asyncio.get_running_loop()
        def _go():
            db = get_sync_db()
            try:
                return process_pending_deliveries_sync(db)
            finally:
                db.close()
        n = await loop.run_in_executor(None, _go)
        if n:
            logger.info("Processed %d webhook deliveries", n) 

    async def _process_pending_runs(self):
        loop = asyncio.get_running_loop()

        def _find_pending():
            db = get_sync_db()
            try:
                return db.query(EvalRun).filter(
                    EvalRun.status == "pending"
                ).limit(5).all()
            finally:
                db.close()

        pending = await loop.run_in_executor(None, _find_pending)

        for run in pending:
            logger.info(f"Worker picking up pending run {run.id}")
            await loop.run_in_executor(None, self._mark_run_running, run.id)

    def _mark_run_running(self, run_id: str):
        db = get_sync_db()
        try:
            run = db.query(EvalRun).filter_by(id=run_id).first()
            if run and run.status == "pending":
                run.status     = "running"
                run.started_at = datetime.utcnow()
                db.commit()
        finally:
            db.close()


    async def _score_unscored_spans(self) -> int:
        loop = asyncio.get_running_loop()

        def _fetch_unscored():
            db = get_sync_db()
            try:
                return db.query(Span).filter(
                    Span.judge_score == None,
                    Span.output      != "",
                    Span.input       != "",
                    Span.error       == ""
                ).order_by(Span.timestamp.desc()).limit(self.SCORE_BATCH_SIZE).all()
            finally:
                db.close()

        spans = await loop.run_in_executor(None, _fetch_unscored)

        if not spans:
            return 0

        logger.info(f"Worker scoring {len(spans)} unscored spans")

        for span in spans:
            try:
                judged = await self._score_span(span.input, span.output,
                                                (span.span_metadata or {}).get("conversation"))
                if judged is None:
                    logger.warning(
                        "Span %s: judge returned unparseable response, "
                        "marking as unscorable (score=-1) to stop retry loop",
                        span.id,
                    )
                    score, reason = -1.0, ""
                else:
                    score, reason = judged
                await loop.run_in_executor(None, self._save_score, span.id, score, reason)
                self._score_failures.pop(span.id, None)
            except Exception:
                # Provider outage etc. Retry on later ticks, but give up after
                # MAX_RETRIES so one poisoned span can't block the queue forever.
                n = self._score_failures.get(span.id, 0) + 1
                self._score_failures[span.id] = n
                logger.exception(f"Failed to score span {span.id} (attempt {n})")
                if n >= self.MAX_RETRIES:
                    await loop.run_in_executor(None, self._save_score, span.id, -1.0)
                    self._score_failures.pop(span.id, None)
        return len(spans)

    async def _score_span(self, input_text: str, output: str,
                          conversation: Optional[dict] = None) -> Optional[tuple]:
        """(score 1-10, one-sentence reason) from the judge, or None if the reply has no score."""
        from ..core.llm import chat
        from ..core.span_judge import build_judge_prompt, parse_judgement
        loop = asyncio.get_running_loop()
        system, user = build_judge_prompt(input_text, output, conversation)

        def _call() -> Optional[tuple]:
            result = chat(messages=[{"role": "user", "content": user}], system=system,
                          model="fast", max_tokens=150)
            return parse_judgement(result)

        return await loop.run_in_executor(None, _call)

    def _save_score(self, span_id: str, score: float, reason: str = ""):
        db = get_sync_db()
        try:
            span = db.query(Span).filter_by(id=span_id).first()
            if span:
                span.judge_score = score
                if reason:
                    # Reassign a copy so SQLAlchemy sees the JSON change. The span is re-read
                    # here, so a label a person added since scoring started is kept.
                    span.span_metadata = {**(span.span_metadata or {}), "judge": {"reason": reason}}
                db.commit()
        finally:
            db.close()

    # ── Regression detection (per project) ──────────────────────────────────

    def _collect_metrics(self) -> dict:
        """{project_id: {"recent": {...}, "baseline": {...}}} for projects with recent traffic."""
        from sqlalchemy import func, case
        db = get_sync_db()
        try:
            now      = time.time()
            hour_ago = now - 3600
            week_ago = now - 604800
            scored   = Span.judge_score >= 0

            recent_rows = db.query(
                Span.project_id,
                func.count(Span.id).label("total"),
                func.sum(case((scored, 1), else_=0)).label("scored"),
                func.avg(case((scored, Span.judge_score))).label("avg_score"),
                func.avg(Span.duration_ms).label("avg_latency_ms"),
                func.sum(case(((Span.error != None) & (Span.error != ""), 1), else_=0)).label("errors"),
            ).filter(Span.timestamp >= hour_ago).group_by(Span.project_id).all()

            baseline_rows = {
                r.project_id: r for r in db.query(
                    Span.project_id,
                    func.avg(case((scored, Span.judge_score))).label("avg_score"),
                    func.avg(Span.duration_ms).label("avg_latency_ms"),
                ).filter(
                    Span.timestamp >= week_ago, Span.timestamp < hour_ago
                ).group_by(Span.project_id).all()
            }

            out = {}
            for r in recent_rows:
                total  = int(r.total or 0)
                n_scored = int(r.scored or 0)
                base   = baseline_rows.get(r.project_id)
                out[r.project_id] = {
                    "recent": {
                        # None => too few scored spans to judge quality yet
                        "avg_score":      float(r.avg_score) if n_scored >= 10 and r.avg_score is not None else None,
                        "avg_latency_ms": float(r.avg_latency_ms or 0),
                        "error_rate":     (int(r.errors or 0) / total) if total else 0.0,
                        "count":          total,
                    },
                    "baseline": {
                        "avg_score":      float(base.avg_score or 0) if base else 0.0,
                        "avg_latency_ms": float(base.avg_latency_ms or 0) if base else 0.0,
                    },
                }
            return out
        finally:
            db.close()

    async def _check_regressions(self):
        loop = asyncio.get_running_loop()
        per_project = await loop.run_in_executor(None, self._collect_metrics)

        for project_id, m in per_project.items():
            if m["recent"]["count"] < 10:
                continue
            regressions = await detector.check_all(m["recent"], m["baseline"])
            if not regressions:
                continue

            created = await loop.run_in_executor(None, self._save_alerts, project_id, regressions)
            for reg in created:
                await self._broadcast(project_id, {
                    "type":     "new_alert",
                    "severity": reg.severity,
                    "message":  reg.message,
                })

    def _save_alerts(self, project_id: str, regressions: list) -> list:
        """Persist alerts for one project (skipping ones already open) and queue webhooks."""
        from ..db.models import Project, WebhookDelivery
        from datetime import datetime

        db = get_sync_db()
        created = []
        try:
            project = db.query(Project).filter_by(id=project_id).first()
            if not project:
                return []

            cutoff = datetime.utcfromtimestamp(time.time() - self.ALERT_COOLDOWN_S)
            open_types = {
                a.type for a in db.query(Alert).filter(
                    Alert.project_id == project_id,
                    Alert.resolved   == False,
                    Alert.created_at >= cutoff,
                ).all()
            }

            for reg in regressions:
                if reg.type in open_types:
                    continue
                alert = Alert(
                    project_id   = project_id,
                    type         = reg.type,
                    severity     = reg.severity,
                    message      = f"{reg.message}. {reg.action}",
                    metric_value = reg.metric,
                    threshold    = reg.baseline,
                    resolved     = False,
                    webhook_url  = project.webhook_url,
                )
                db.add(alert)
                db.flush()
                created.append(reg)

                if project.webhook_url:
                    text = (f"TraceMind alert [{reg.severity.upper()}] "
                            f"project '{project.name}': {reg.message}. {reg.action}")
                    db.add(WebhookDelivery(
                        alert_id    = alert.id,
                        project_id  = project_id,
                        webhook_url = project.webhook_url,
                        # "text" makes this a valid Slack incoming-webhook body;
                        # generic receivers get the structured fields too.
                        payload_json = {
                            "text":       text,
                            "alert_id":   alert.id,
                            "project":    project.name,
                            "type":       reg.type,
                            "severity":   reg.severity,
                            "message":    reg.message,
                            "action":     reg.action,
                            "timestamp":  time.time(),
                        },
                    ))
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to save alerts: {e}")
            return []
        finally:
            db.close()
        return created
