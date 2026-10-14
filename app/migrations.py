"""Tiny idempotent migration runner.

`Base.metadata.create_all` creates missing tables but never alters existing ones, so schema changes to
tables that already hold data go here. Each migration runs once (recorded in schema_migrations) and every
statement is written to be safe to re-run. Add new migrations to the END of MIGRATIONS; never edit old ones.
"""
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

MIGRATIONS: list[tuple[str, list[str]]] = [
    (
        "001_handoff_state_machine",
        [
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS handoff_state VARCHAR(24) NOT NULL DEFAULT 'BOT_ACTIVE'",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS handoff_reason VARCHAR(48)",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS handoff_priority VARCHAR(8)",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS unresolved_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS human_request_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS failure_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS offer_pending BOOLEAN NOT NULL DEFAULT false",
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS queued_at TIMESTAMPTZ",
            # backfill from the legacy mode/needs_human/status columns
            "UPDATE conversations SET handoff_state = CASE "
            "WHEN status = 'resolved' THEN 'RESOLVED' "
            "WHEN mode = 'human' AND needs_human THEN 'HUMAN_QUEUED' "
            "WHEN mode = 'human' THEN 'HUMAN_ACTIVE' ELSE 'BOT_ACTIVE' END "
            "WHERE handoff_state = 'BOT_ACTIVE'",
        ],
    ),
    (
        "002_message_external_id",
        [
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS external_id VARCHAR(160)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_external ON messages (conversation_id, external_id) "
            "WHERE external_id IS NOT NULL",
        ],
    ),
    (
        "003_reasoned_escalation",
        [
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS handoff_summary TEXT",
            "ALTER TABLE decision_log ADD COLUMN IF NOT EXISTS score DOUBLE PRECISION",
            "ALTER TABLE decision_log ADD COLUMN IF NOT EXISTS rubric TEXT",
        ],
    ),
    (
        "004_message_sequence_and_visibility",
        [
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS last_seq INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS seq INTEGER",
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS visibility VARCHAR(8) NOT NULL DEFAULT 'public'",
            # number existing messages per conversation in their original (id) order; nothing is deleted or reordered
            "UPDATE messages m SET seq = r.rn FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY conversation_id ORDER BY id) AS rn FROM messages) r "
            "WHERE m.id = r.id AND m.seq IS NULL",
            "UPDATE conversations c SET last_seq = COALESCE((SELECT MAX(seq) FROM messages WHERE conversation_id = c.id), 0)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_conv_seq ON messages (conversation_id, seq)",
        ],
    ),
    (
        "005_verified_identity",
        [
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS identity_id INTEGER",
            "CREATE INDEX IF NOT EXISTS ix_conversations_identity_id ON conversations (identity_id)",
        ],
    ),
]


async def run_migrations(engine: AsyncEngine) -> list[str]:
    applied_now: list[str] = []
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS schema_migrations (id TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())"))
        await conn.execute(text("SELECT pg_advisory_xact_lock(727001)"))  # serialise concurrent app starts
        done = {r[0] for r in await conn.execute(text("SELECT id FROM schema_migrations"))}
        for mid, statements in MIGRATIONS:
            if mid in done:
                continue
            for stmt in statements:
                await conn.execute(text(stmt))
            await conn.execute(text("INSERT INTO schema_migrations (id) VALUES (:i)"), {"i": mid})
            applied_now.append(mid)
    return applied_now
