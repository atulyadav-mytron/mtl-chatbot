"""Conversation/message persistence, handoff, and human-answer learning (channel-agnostic)."""
import hashlib
from datetime import datetime, timedelta, timezone

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import ChannelContact, ChatMessage, Conversation, KnowledgeBase, SessionLocal
from app.ingestion.whatsapp_parser import Message, chunk_conversation, mask_pii
from app.llm import get_embeddings

def identity_cutoff(conv: Conversation | None) -> datetime | None:
    """Messages older than this are treated as DELETED for verified-email conversations (enforced at read time, then
    physically removed by the purge job). None = anonymous conversation, no 7-day rule."""
    if conv is None or conv.identity_id is None:
        return None
    return datetime.now(timezone.utc) - timedelta(days=get_settings().identity_retention_days)


async def get_or_create(conv_id: str) -> Conversation:
    async with SessionLocal() as s:
        await s.execute(insert(Conversation).values(id=conv_id, channel=conv_id.split(":", 1)[0]).on_conflict_do_nothing(index_elements=["id"]))
        await s.commit()
        return await s.get(Conversation, conv_id)


async def add_message(conv_id: str, sender: str, content: str, staff_name: str | None = None,
                      external_id: str | None = None, visibility: str = "public") -> int | None:
    """Persist ONE message in the conversation's single history. Returns the message id once it is committed,
    or None if (conversation, external_id) was already stored (a duplicate delivery from a channel/retry).

    `seq` is the per-conversation order. It is allocated by bumping conversations.last_seq, which takes a row lock held
    until commit, so sequence order == commit order. Clients can therefore page with `seq > last_seen` and never skip
    a message that committed late (a global id cannot give that guarantee).
    sender: customer | ai | human | system.  visibility: public | internal (internal is never sent to customers)."""
    async with SessionLocal() as s:
        seq = (await s.execute(update(Conversation).where(Conversation.id == conv_id)
                               .values(last_seq=Conversation.last_seq + 1, updated_at=func.now()).returning(Conversation.last_seq))).scalar_one()
        res = await s.execute(
            insert(ChatMessage).values(conversation_id=conv_id, sender=sender, content=content, staff_name=staff_name,
                                       external_id=external_id, seq=seq, visibility=visibility)
            .on_conflict_do_nothing(index_elements=["conversation_id", "external_id"], index_where=ChatMessage.external_id.is_not(None))
            .returning(ChatMessage.id))
        mid = res.scalar_one_or_none()
        if mid is None:  # duplicate: roll back, which also releases the sequence number
            await s.rollback()
            return None
        await s.commit()
        return mid


# ---- unified read side: one query + one serializer for every sender type --------------------------------------------
SENDER_TYPE = {"customer": "user", "ai": "assistant", "human": "human_agent", "system": "system"}


def serialize_message(m: ChatMessage, public_conversation_id: str | None = None) -> dict:
    """Customer-facing shape. Deliberately omits internal fields (staff identity beyond a display name, visibility, raw external ids)."""
    md = {}
    if m.sender == "customer" and m.external_id and m.external_id.startswith("web:"):
        md["client_msg_id"] = m.external_id[4:]  # lets the widget reconcile its optimistic bubble
    return {
        "id": m.id, "seq": m.seq, "conversation_id": public_conversation_id or m.conversation_id,
        "sender_type": SENDER_TYPE.get(m.sender, "system"), "sender_id": None,
        "sender_name": m.staff_name if m.sender == "human" else None,
        "content": m.content, "created_at": m.created_at.isoformat() if m.created_at else None,
        "status": "delivered", "metadata": md,
    }


async def fetch_public_messages(conv_id: str, after_seq: int | None = None, before_seq: int | None = None, limit: int = 50,
                                since: datetime | None = None) -> dict:
    """Customer-visible history of ONE conversation, ascending by seq.
    - no cursor: the latest `limit` messages;  before_seq: the page of older messages;  after_seq: messages newer than the cursor."""
    limit = max(1, min(limit, 200))
    base = select(ChatMessage).where(ChatMessage.conversation_id == conv_id, ChatMessage.visibility == "public")
    if since is not None:
        base = base.where(ChatMessage.created_at >= since)  # retention: expired messages are invisible immediately
    async with SessionLocal() as s:
        if after_seq is not None:
            rows = list(await s.scalars(base.where(ChatMessage.seq > after_seq).order_by(ChatMessage.seq.asc()).limit(limit + 1)))
            more_after, more_before = len(rows) > limit, False
            rows = rows[:limit]
        else:
            q = base.where(ChatMessage.seq < before_seq) if before_seq is not None else base
            rows = list(await s.scalars(q.order_by(ChatMessage.seq.desc()).limit(limit + 1)))
            more_before, more_after = len(rows) > limit, False
            rows = list(reversed(rows[:limit]))
    return {"rows": rows, "has_more_before": more_before, "has_more_after": more_after}


async def get_public_by_ids(conv_id: str, ids: list[int]) -> list[ChatMessage]:
    if not ids:
        return []
    async with SessionLocal() as s:
        return list(await s.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conv_id, ChatMessage.id.in_(ids),
                                                              ChatMessage.visibility == "public").order_by(ChatMessage.seq)))


async def set_state(conv_id: str, **fields) -> None:
    """Update plain (non-handoff) columns such as `learned`. Ownership changes go through app.handoff.store."""
    async with SessionLocal() as s:
        await s.execute(update(Conversation).where(Conversation.id == conv_id).values(**fields))
        await s.commit()


async def load_history(conv_id: str, exclude_id: int | None = None, limit: int = 40, since: datetime | None = None) -> list[BaseMessage]:
    """Conversation memory, rebuilt from the messages table (single source of truth, scoped to this conversation)."""
    async with SessionLocal() as s:
        q = (select(ChatMessage).where(ChatMessage.conversation_id == conv_id, ChatMessage.visibility == "public",
                                       ChatMessage.sender.in_(["customer", "ai", "human"]),
                                       *([ChatMessage.created_at >= since] if since is not None else [])).order_by(ChatMessage.seq.desc()).limit(limit))
        rows = list(await s.scalars(q))
    return [HumanMessage(r.content) if r.sender == "customer" else AIMessage(r.content)
            for r in reversed(rows) if r.id != exclude_id]


async def erase_conversation(conv_id: str) -> dict:
    """Privacy request: remove a conversation, its contact record, and knowledge chunks learned from it."""
    chash = hashlib.sha256(conv_id.encode()).hexdigest()[:12]
    async with SessionLocal() as s:
        kb = await s.execute(delete(KnowledgeBase).where(KnowledgeBase.source == "human_handoff", KnowledgeBase.meta["conversation"].astext == chash))
        msgs = await s.execute(delete(ChatMessage).where(ChatMessage.conversation_id == conv_id))
        await s.execute(delete(ChannelContact).where(ChannelContact.conversation_id == conv_id))
        conv = await s.execute(delete(Conversation).where(Conversation.id == conv_id))
        await s.commit()
    return {"messages": msgs.rowcount, "knowledge_chunks": kb.rowcount, "conversation": conv.rowcount}


async def purge_old(days: int) -> int:
    """Retention: delete finished conversations (RESOLVED/CLOSED) with no activity for `days` days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    async with SessionLocal() as s:
        ids = list(await s.scalars(select(Conversation.id).where(Conversation.handoff_state.in_(["RESOLVED", "CLOSED"]), Conversation.updated_at < cutoff)))
    for cid in ids:
        await erase_conversation(cid)
    return len(ids)


async def learn_from_conversation(conv_id: str) -> int:
    """Embed a resolved conversation (PII-masked) into knowledge_base. Returns chunks added."""
    async with SessionLocal() as s:
        rows = list(await s.scalars(select(ChatMessage).where(
            ChatMessage.conversation_id == conv_id, ChatMessage.visibility == "public", ChatMessage.sender.in_(["customer", "ai", "human"])).order_by(ChatMessage.seq)))
    msgs = [Message(r.created_at, r.sender, mask_pii(r.content), r.sender != "customer") for r in rows]
    chunks = chunk_conversation(msgs)
    if not chunks:
        return 0
    vectors = await get_embeddings().aembed_documents(chunks)
    values = [
        {
            "source": "human_handoff",
            "content": c,
            "content_hash": hashlib.sha256(c.encode()).hexdigest(),
            "meta": {"conversation": hashlib.sha256(conv_id.encode()).hexdigest()[:12], "chunk_index": i},
            "embedding": v,
        }
        for i, (c, v) in enumerate(zip(chunks, vectors))
    ]
    async with SessionLocal() as s:
        await s.execute(insert(KnowledgeBase).values(values).on_conflict_do_nothing(index_elements=["content_hash"]))
        await s.commit()
    return len(chunks)
