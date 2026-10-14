"""Handoff state machine. The single source of truth is conversations.handoff_state; the legacy
mode / needs_human / status columns are derived from it so older clients keep working."""
from enum import Enum


class HandoffState(str, Enum):
    BOT_ACTIVE = "BOT_ACTIVE"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    HANDOFF_REQUESTED = "HANDOFF_REQUESTED"  # decided to escalate; queue not yet confirmed
    HUMAN_QUEUED = "HUMAN_QUEUED"  # durably queued for staff
    HUMAN_ACTIVE = "HUMAN_ACTIVE"  # a staff member has replied / taken over
    RESOLVED = "RESOLVED"
    CLOSED = "CLOSED"


S = HandoffState
ALLOWED: dict[HandoffState, set[HandoffState]] = {
    S.BOT_ACTIVE: {S.CLARIFICATION_REQUIRED, S.HANDOFF_REQUESTED, S.HUMAN_ACTIVE, S.RESOLVED, S.CLOSED},
    S.CLARIFICATION_REQUIRED: {S.BOT_ACTIVE, S.HANDOFF_REQUESTED, S.HUMAN_ACTIVE, S.RESOLVED, S.CLOSED},
    S.HANDOFF_REQUESTED: {S.HUMAN_QUEUED, S.HUMAN_ACTIVE, S.BOT_ACTIVE, S.RESOLVED, S.CLOSED},
    S.HUMAN_QUEUED: {S.HUMAN_ACTIVE, S.BOT_ACTIVE, S.RESOLVED, S.CLOSED},
    S.HUMAN_ACTIVE: {S.BOT_ACTIVE, S.RESOLVED, S.CLOSED},
    S.RESOLVED: {S.BOT_ACTIVE, S.CLOSED},  # customer writes again -> reopen
    S.CLOSED: {S.BOT_ACTIVE},  # a new message after closing starts a fresh case
}

BOT_REPLY_STATES = {S.BOT_ACTIVE, S.CLARIFICATION_REQUIRED}  # only here may the bot answer
HUMAN_OWNED = {S.HANDOFF_REQUESTED, S.HUMAN_QUEUED, S.HUMAN_ACTIVE}  # bot must stay silent
WAITING_FOR_STAFF = {S.HANDOFF_REQUESTED, S.HUMAN_QUEUED}


def sources_for(to: HandoffState) -> list[HandoffState]:
    """States from which a transition to `to` is legal."""
    return [s for s, targets in ALLOWED.items() if to in targets]


def legacy_fields(state: HandoffState) -> dict:
    return {
        "mode": "human" if state in HUMAN_OWNED else "ai",
        "needs_human": state in WAITING_FOR_STAFF,
        "status": {S.RESOLVED: "resolved", S.CLOSED: "closed"}.get(state, "open"),
    }
