from datetime import datetime

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import get_settings

settings = get_settings()
engine = create_async_engine(settings.async_database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


class Base(DeclarativeBase):
    pass


class KnowledgeBase(Base):
    __tablename__ = "knowledge_base"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(64))  # e.g. "whatsapp_history"
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True)  # idempotent re-ingest
    meta: Mapped[dict] = mapped_column("metadata", JSONB, default=dict)
    embedding: Mapped[list[float]] = mapped_column(HALFVEC(settings.embedding_dim))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index(
            "ix_kb_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
        ),
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)  # thread id, e.g. "web:<sid>"
    channel: Mapped[str] = mapped_column(String(32))
    mode: Mapped[str] = mapped_column(String(8), default="ai")  # ai | human
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | resolved
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False)  # waiting for staff
    learned: Mapped[bool] = mapped_column(Boolean, default=False)
    # Handoff state machine (see app/handoff/states.py). mode/needs_human/status are kept in sync for old clients.
    handoff_state: Mapped[str] = mapped_column(String(24), default="BOT_ACTIVE", server_default="BOT_ACTIVE")
    handoff_reason: Mapped[str | None] = mapped_column(String(48))
    handoff_priority: Mapped[str | None] = mapped_column(String(8))
    unresolved_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    human_request_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    offer_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    handoff_summary: Mapped[str | None] = mapped_column(Text)  # staff-facing case summary (PII-masked)
    last_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # last message sequence number issued
    identity_id: Mapped[int | None] = mapped_column(Integer, index=True)  # verified-email owner (web only); drives 7-day retention
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ChatMessage(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), index=True)
    sender: Mapped[str] = mapped_column(String(16))  # customer | ai | human
    staff_name: Mapped[str | None] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(160))  # channel message id -> durable de-duplication
    seq: Mapped[int | None] = mapped_column(Integer)  # per-conversation order, assigned under the conversation row lock
    visibility: Mapped[str] = mapped_column(String(8), default="public", server_default="public")  # public | internal (never sent to customers)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("uq_messages_external", "conversation_id", "external_id", unique=True,
              postgresql_where=text("external_id IS NOT NULL")),
        Index("uq_messages_conv_seq", "conversation_id", "seq", unique=True),
    )


class ChannelContact(Base):
    """Where to send replies for channels whose conversation id can't hold the address (email)."""
    __tablename__ = "channel_contacts"

    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), primary_key=True)
    address: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(String(300), default="")
    last_message_id: Mapped[str] = mapped_column(String(500), default="")


class DecisionLog(Base):
    """One row per bot turn: what the policy decided and why. Powers handoff/resolution metrics and audits."""
    __tablename__ = "decision_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    conv_hash: Mapped[str] = mapped_column(String(16))  # hash, never the raw conversation id
    channel: Mapped[str] = mapped_column(String(16))
    decision: Mapped[str] = mapped_column(String(12))
    reason_code: Mapped[str] = mapped_column(String(48))
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    llm_decision: Mapped[str | None] = mapped_column(String(12))
    overridden: Mapped[bool] = mapped_column(Boolean, default=False)
    human_level: Mapped[str] = mapped_column(String(8), default="NONE")
    sensitive: Mapped[str | None] = mapped_column(String(32))
    grounded: Mapped[bool] = mapped_column(Boolean, default=False)
    best_distance: Mapped[float | None] = mapped_column(Float)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    state_after: Mapped[str] = mapped_column(String(24))
    score: Mapped[float | None] = mapped_column(Float)  # escalation rubric total (triage turns)
    rubric: Mapped[str | None] = mapped_column(Text)  # JSON breakdown of the rubric


class StaffPresence(Base):
    """Heartbeat written by the admin inbox so the bot can tell whether anyone is actually online."""
    __tablename__ = "staff_presence"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Identity(Base):
    """A VERIFIED email address (proved by a one-time code). Its web chat is kept for identity_retention_days."""
    __tablename__ = "identities"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdentityCode(Base):
    """One-time verification codes. Only an HMAC of the code is stored."""
    __tablename__ = "identity_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    consumed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
    from app.migrations import run_migrations

    await run_migrations(engine)
