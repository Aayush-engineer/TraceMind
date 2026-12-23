"""Fill a fresh TraceMind with realistic demo data - no LLM key needed.

    python -m backend.demo            # creates (or reuses) the "demo" project
    python -m backend.demo --reset    # wipe the demo project and start over

Creates ~160 traces over the last 48 hours for a support-bot. Answer quality is
good until six hours ago, then the refund flow starts failing, so the dashboard,
failure list, cost view and regression alert all have something real to show.
Scores are written directly, so this works without GROQ_API_KEY.
"""
import argparse
import random
import secrets
import time
import uuid

from .db.database import get_sync_db, sync_engine
from .db.models import Base, CostRecord, Project, Span

DEMO_NAME = "demo-support-bot"

GOOD = [
    ("How do I reset my password?", "Go to Settings > Security > Reset password and follow the emailed link.", 9.2),
    ("What are your support hours?", "Support is available Monday to Friday, 9am to 6pm UTC.", 9.0),
    ("Can I change my billing email?", "Yes. Open Billing > Details and edit the billing email.", 8.8),
    ("Do you offer an annual plan?", "Yes, annual billing gives two months free on every plan.", 9.1),
    ("How do I export my data?", "Use Settings > Data > Export. You will get a download link by email.", 8.9),
]
REFUND_OK = ("How do I get a refund?", "Refunds are available within 30 days. Open Billing > Request refund.", 9.0)
REFUND_BAD = [
    ("How do I get a refund?", "I'm sorry, I can't help with that request.", 2.0),
    ("Can I get my money back?", "Please contact your bank about the charge.", 2.5),
    ("I want a refund for my last invoice", "I am unable to assist with billing questions.", 1.5),
]


# What a judge would say about each canned answer, so the dashboard shows "why" without an LLM key.
REASONS = {
    "I'm sorry, I can't help with that request.": "Refuses an ordinary billing question instead of pointing to the refund flow.",
    "Please contact your bank about the charge.": "Deflects to the bank although the product has a refund process.",
    "I am unable to assist with billing questions.": "Declines without offering any next step.",
    REFUND_OK[1]: "Correct policy and tells the user exactly where to request it.",
}


def _reason(answer: str, score: float) -> str:
    return REASONS.get(answer) or ("Clear, correct and actionable." if score >= 7 else "Does not answer the question.")


def _span(project_id, ts, q, a, score, rng, model="openai/gpt-oss-20b", error=False):
    tin, tout = rng.randint(120, 400), rng.randint(30, 160)
    cost = round((tin * 0.17 + tout * 0.36) / 1_000_000, 8)
    tid = uuid.uuid4().hex
    return Span(
        span_id=uuid.uuid4().hex[:16], trace_id=tid, project_id=project_id,
        name="support_answer", input=q, output="" if error else a,
        error="upstream timeout" if error else "",
        duration_ms=rng.uniform(350, 1800) if not error else 30000.0,
        judge_score=None if error else score,
        status="error" if error else "success",
        span_metadata={"provider": "groq", "model": model, "input_tokens": tin,
                       "output_tokens": tout, "source": "demo",
                       **({} if error else {"judge": {"reason": _reason(a, score)}})},
        tokens_in=tin, tokens_out=tout, cost_usd=cost, timestamp=ts,
        tool_calls_json=[],
    )


def seed(reset: bool = False) -> tuple[str, str, int]:
    Base.metadata.create_all(bind=sync_engine)
    db = get_sync_db()
    try:
        project = db.query(Project).filter(Project.name == DEMO_NAME).first()
        if project and reset:
            db.query(CostRecord).filter(CostRecord.project_id == project.id).delete()
            db.query(Span).filter(Span.project_id == project.id).delete()
            db.delete(project)
            db.commit()
            project = None
        if project:
            n = db.query(Span).filter(Span.project_id == project.id).count()
            return project.id, project.api_key, n

        project = Project(name=DEMO_NAME, description="Demo data - safe to delete",
                          api_key=f"ef_live_{secrets.token_urlsafe(32)}")
        db.add(project)
        db.flush()

        rng = random.Random(7)          # same demo every time
        now = time.time()
        spans = []
        for i in range(160):
            ts = now - (47.5 * 3600) * (1 - i / 160)
            recent = (now - ts) < 6 * 3600
            if rng.random() < 0.06:
                spans.append(_span(project.id, ts, *GOOD[0][:2], 0, rng, error=True))
                continue
            if rng.random() < (0.5 if recent else 0.22):   # refund questions: more of them, and failing, lately
                if recent:
                    q, a, s = rng.choice(REFUND_BAD)
                else:
                    q, a, s = REFUND_OK
            else:
                q, a, s = rng.choice(GOOD)
            spans.append(_span(project.id, ts, q, a, round(max(1, min(10, s + rng.uniform(-0.6, 0.6))), 1), rng))
        db.add_all(spans)
        for sp in spans:
            if sp.tokens_in:
                db.add(CostRecord(project_id=project.id, provider="groq", model="openai/gpt-oss-20b",
                                  operation=sp.name, tokens_in=sp.tokens_in, tokens_out=sp.tokens_out,
                                  cost_usd=sp.cost_usd, timestamp=sp.timestamp))
        db.commit()
        return project.id, project.api_key, len(spans)
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reset", action="store_true", help="delete the demo project and recreate it")
    args = ap.parse_args()
    pid, key, n = seed(args.reset)
    print(f"\nDemo project ready: {DEMO_NAME} ({n} traces)\n")
    print(f"  Project ID : {pid}")
    print(f"  API key    : {key}")
    print("\nNext: start the backend (uvicorn backend.main:app --port 8000), open the dashboard,")
    print("paste the project ID and API key, and look at the refund failures from the last 6 hours.\n")


if __name__ == "__main__":
    main()
