"""Persistence for the handoff state machine. Every ownership change is a single guarded UPDATE
(compare-and-set on the current state), so concurrent bot / staff / duplicate-webhook actions cannot
both win."""
from datetime import datetime, timezone

from sqlalchemy import update

from app.db import Conversation, SessionLocal
from app.handoff.states import BOT_REPLY_STATES, HandoffState, legacy_fields, sources_for


async def transition(conv_id: str, to: HandoffState, *, expected: set[HandoffState] | None = None, **fields) -> bool:
    """Move to `to` only if the current state is a legal predecessor (and in `expected`, if given).
    Returns False when the guard fails (someone else changed the state first)."""
    allowed = {s.value for s in sources_for(to)}
    if expected is not None:
        allowed &= {s.value for s in expected}
    values = {"handoff_state": to.value, "updated_at": datetime.now(timezone.utc), **legacy_fields(to), **fields}
    async with SessionLocal() as db:
        res = await db.execute(update(Conversation).where(Conversation.id == conv_id, Conversation.handoff_state.in_(allowed))
                               .values(**values))
        await db.commit()
    return res.rowcount == 1


async def apply_bot_turn(conv_id: str, to: HandoffState, **fields) -> bool:
    """Record the outcome of a bot turn, but only while the bot still owns the conversation.
    This is the guard against a bot reply racing a staff takeover."""
    assert to in BOT_REPLY_STATES
    values = {"handoff_state": to.value, "updated_at": datetime.now(timezone.utc), **legacy_fields(to), **fields}
    async with SessionLocal() as db:
        res = await db.execute(update(Conversation).where(
            Conversation.id == conv_id, Conversation.handoff_state.in_([s.value for s in BOT_REPLY_STATES])).values(**values))
        await db.commit()
    return res.rowcount == 1


async def get_state(conv_id: str) -> HandoffState:
    async with SessionLocal() as db:
        c = await db.get(Conversation, conv_id)
    return HandoffState(c.handoff_state) if c else HandoffState.BOT_ACTIVE
