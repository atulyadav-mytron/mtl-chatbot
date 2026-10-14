import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select

from app import conversations as cv
from app.channels import email as email_channel
from app.channels import telegram, whatsapp
from app.config import get_settings
from app.db import ChatMessage, Conversation, DecisionLog, Identity, SessionLocal
from app.handoff import store
from app.handoff.queue import touch_presence
from app.handoff.states import HUMAN_OWNED, WAITING_FOR_STAFF, HandoffState
from app.observability import metrics
from app.ratelimit import RateLimiter

S = HandoffState
_fail_limiter = RateLimiter(get_settings().admin_fail_max, 600)


def require_admin(request: Request, x_admin_token: str = Header(default="")) -> None:
    ip = request.client.host if request.client else "unknown"
    if _fail_limiter.over(ip):
        raise HTTPException(429, "Too many failed attempts. Try again later.")
    expected = get_settings().admin_token
    if not expected or not hmac.compare_digest(x_admin_token, expected):
        _fail_limiter.hit(ip)
        metrics.inc("admin_auth_failures_total")
        raise HTTPException(403, "Forbidden")


router = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])


class ReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    staff_name: str = Field(default="Support", max_length=64)


class ResolveIn(BaseModel):
    learn: bool = False


async def _conv(conv_id: str) -> Conversation:
    async with SessionLocal() as s:
        c = await s.get(Conversation, conv_id)
    if c is None:
        raise HTTPException(404, "Not found")
    return c


@router.get("/conversations")
async def list_conversations(scope: str = "needs_human"):
    await touch_presence()  # the inbox polls this endpoint, so a recent call means staff are online
    prio = case((Conversation.handoff_priority == "URGENT", 0), (Conversation.handoff_priority == "HIGH", 1), (Conversation.handoff_priority == "NORMAL", 2), else_=3)
    q = select(Conversation).order_by(prio, Conversation.queued_at.asc().nulls_last(), Conversation.updated_at.desc()).limit(100)
    if scope == "needs_human":
        q = q.where(Conversation.handoff_state.in_([s.value for s in WAITING_FOR_STAFF]))
    elif scope == "human":
        q = q.where(Conversation.handoff_state.in_([s.value for s in HUMAN_OWNED]))
    async with SessionLocal() as s:
        rows = list(await s.scalars(q))
        emails = dict((await s.execute(select(Identity.id, Identity.email).where(Identity.id.in_([c.identity_id for c in rows if c.identity_id])))).all()) if rows else {}
        return [
            {"id": c.id, "email": emails.get(c.identity_id), "channel": c.channel, "mode": c.mode, "status": c.status, "needs_human": c.needs_human, "learned": c.learned,
             "updated_at": c.updated_at, "state": c.handoff_state, "reason": c.handoff_reason, "priority": c.handoff_priority,
             "queued_at": c.queued_at, "summary": c.handoff_summary}
            for c in rows
        ]


@router.get("/conversations/{conv_id}/messages")
async def messages(conv_id: str):
    conv = await _conv(conv_id)
    since = cv.identity_cutoff(conv)  # expired messages of verified users are deleted data: staff must not see them either
    async with SessionLocal() as s:
        q = select(ChatMessage).where(ChatMessage.conversation_id == conv_id)
        if since is not None:
            q = q.where(ChatMessage.created_at >= since)
        rows = await s.scalars(q.order_by(ChatMessage.seq, ChatMessage.id))
        return [{"id": m.id, "seq": m.seq, "visibility": m.visibility, "sender": m.sender, "staff_name": m.staff_name, "content": m.content, "created_at": m.created_at} for m in rows]


@router.post("/conversations/{conv_id}/reply")
async def reply(conv_id: str, body: ReplyIn):
    conv = await _conv(conv_id)
    # Deliver first: if the channel refuses (e.g. WhatsApp 24h window), nothing is recorded as sent.
    if conv.channel == "telegram":
        await telegram.send_text(conv_id.split(":", 1)[1], body.text)
    elif conv.channel == "whatsapp":
        try:
            await whatsapp.send_reply(conv_id, body.text)
        except whatsapp.WindowClosed as e:
            raise HTTPException(409, str(e)) from e
    elif conv.channel == "email":
        await email_channel.send_reply(conv_id, body.text)
    # web widget: nothing to push, it polls
    if S(conv.handoff_state) != S.HUMAN_ACTIVE:  # staff reply = staff own the conversation (also proactive takeover)
        await store.transition(conv_id, S.HUMAN_ACTIVE, needs_human=False)
    mid = await cv.add_message(conv_id, "human", body.text, body.staff_name)
    metrics.inc("staff_replies_total", channel=conv.channel)
    return {"id": mid}


async def _move(conv_id: str, to: S, **fields):
    conv = await _conv(conv_id)
    if S(conv.handoff_state) == to:
        return conv
    if not await store.transition(conv_id, to, **fields):
        raise HTTPException(409, f"Cannot move from {conv.handoff_state} to {to.value}")
    return conv


@router.post("/conversations/{conv_id}/resume")
async def resume(conv_id: str):
    await _move(conv_id, S.BOT_ACTIVE, unresolved_count=0, human_request_count=0, failure_count=0, offer_pending=False)
    return {"ok": True}


@router.post("/conversations/{conv_id}/resolve")
async def resolve(conv_id: str, body: ResolveIn):
    conv = await _conv(conv_id)
    added = 0
    if body.learn and conv.identity_id is not None:
        raise HTTPException(409, "Chats of verified-email users are deleted after the retention period and cannot be used for training.")
    if body.learn and not conv.learned:
        added = await cv.learn_from_conversation(conv_id)
    await _move(conv_id, S.RESOLVED, learned=conv.learned or body.learn)
    metrics.inc("conversations_resolved_total", channel=conv.channel)
    return {"learned_chunks": added}


@router.post("/conversations/{conv_id}/close")
async def close(conv_id: str):
    await _move(conv_id, S.CLOSED)
    return {"ok": True}


@router.delete("/conversations/{conv_id}")
async def erase(conv_id: str):
    """Privacy erasure request: removes messages, contact record and knowledge chunks learned from this chat."""
    await _conv(conv_id)
    return await cv.erase_conversation(conv_id)


@router.get("/metrics/summary")
async def summary(days: int = 7):
    """Handoff and resolution metrics from the persisted decision log."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with SessionLocal() as s:
        by_decision = (await s.execute(select(DecisionLog.decision, DecisionLog.reason_code, func.count()).where(DecisionLog.created_at >= since).group_by(DecisionLog.decision, DecisionLog.reason_code))).all()
        totals = (await s.execute(select(func.count(), func.avg(DecisionLog.latency_ms), func.sum(DecisionLog.tokens_in), func.sum(DecisionLog.tokens_out),
                                         func.sum(case((DecisionLog.overridden, 1), else_=0)), func.sum(case((DecisionLog.grounded, 1), else_=0))).where(DecisionLog.created_at >= since))).one()
        states = dict((await s.execute(select(Conversation.handoff_state, func.count()).group_by(Conversation.handoff_state))).all())
    n = totals[0] or 0
    return {
        "days": days, "turns": n, "avg_latency_ms": float(totals[1] or 0), "tokens_in": int(totals[2] or 0), "tokens_out": int(totals[3] or 0),
        "llm_overridden_rate": (totals[4] or 0) / n if n else 0, "grounded_rate": (totals[5] or 0) / n if n else 0,
        "decisions": [{"decision": d, "reason": r, "count": c} for d, r, c in by_decision], "conversations_by_state": states,
    }
