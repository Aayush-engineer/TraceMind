"""SQLite must use WAL and a busy timeout, or concurrent writers hit 'database is locked'."""
import asyncio

from sqlalchemy import text

from backend.db.database import AsyncSessionLocal, SessionLocal


def test_sync_connection_uses_wal_and_busy_timeout():
    with SessionLocal() as db:
        assert db.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert db.execute(text("PRAGMA busy_timeout")).scalar() >= 30000


def test_async_connection_uses_wal_and_busy_timeout():
    async def go():
        async with AsyncSessionLocal() as db:
            return (await db.execute(text("PRAGMA journal_mode"))).scalar(), \
                   (await db.execute(text("PRAGMA busy_timeout"))).scalar()
    mode, timeout = asyncio.run(go())
    assert mode == "wal" and timeout >= 30000
