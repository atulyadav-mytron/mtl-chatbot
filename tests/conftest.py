"""Test setup. Integration tests run against a throw-away Postgres database (`mytron_test`) created next to
the dev DB; if Postgres is unreachable they are SKIPPED (never silently passed). The LLM and embedding
providers are always mocked."""
import os

import psycopg
import pytest
import pytest_asyncio

BASE = os.environ.get("TEST_ADMIN_DSN", "postgresql://mytron:mytron@localhost:5432/postgres")
TEST_DB = "mytron_test"
os.environ["DATABASE_URL"] = f"postgresql://mytron:mytron@localhost:5432/{TEST_DB}"
os.environ["ADMIN_TOKEN"] = "test-admin-token-123"
os.environ["LLM_API_KEY"] = "test-llm-key-123456789"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["HANDOFF_WEBHOOK_URL"] = ""


def _db_available() -> bool:
    try:
        with psycopg.connect(BASE, autocommit=True, connect_timeout=3) as c:
            if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,)).fetchone():
                c.execute(f"CREATE DATABASE {TEST_DB}")
        return True
    except Exception:  # noqa: BLE001
        return False


DB_OK = _db_available()


def pytest_collection_modifyitems(config, items):
    if DB_OK:
        return
    skip = pytest.mark.skip(reason="Postgres test database unreachable")
    for item in items:
        if "db" in item.fixturenames:
            item.add_marker(skip)


@pytest_asyncio.fixture(loop_scope="session")
async def db():
    from sqlalchemy import text

    from app import service
    from app.db import SessionLocal, init_db
    from app.handoff import queue
    from app.observability import metrics

    await init_db()
    async with SessionLocal() as s:
        await s.execute(text("TRUNCATE messages, channel_contacts, decision_log, staff_presence, conversations, identities, identity_codes RESTART IDENTITY CASCADE"))
        await s.execute(text("DELETE FROM knowledge_base"))
        await s.commit()
    service._locks.clear()
    service._conv_limiter.reset()
    service._rate_notified.clear()
    metrics.reset()
    queue.set_queue(queue.InboxQueue())
    yield
