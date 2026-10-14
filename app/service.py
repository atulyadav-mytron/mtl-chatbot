"""Channel-independent inbound handling: every channel (web, Telegram, email, WhatsApp) calls `handle_inbound`.

Per customer message:  dedupe -> rate limit -> (if a human owns the chat: stay silent)
                       -> signals -> [generate] -> policy.decide -> execute -> sanitise -> persist.
Generation, the escalation decision and the handoff side effects are three separate steps.
"""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass

from app import conversations as cv
from app.agent import graph as rag
from app.config import get_settings
from app.db import DecisionLog, SessionLocal
from app.handoff import policy, store
from app.handoff.queue import EnqueueResult, get_queue
from app.handoff import reasoning
from app.handoff.signals import HumanLevel, classify_human_request, detect_injection, detect_sensitive, is_persistent, is_smalltalk
from app.handoff.states import BOT_REPLY_STATES, HUMAN_OWNED, HandoffState
from app.observability import metrics, trace_id
from app.ratelimit import RateLimiter
from app.ingestion.whatsapp_parser import mask_pii
from app.safety import sanitize_reply

log = logging.getLogger("service")
S = HandoffState
_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # serialise turns of one conversation (per process)
_conv_limiter = RateLimiter(get_settings().conv_rate_max, get_settings().conv_rate_window)
_rate_notified: dict[str, float] = {}

RATE_NOTICE = "You're sending messages very quickly. Please wait a few minutes and try again."
Q_OK_ONLINE = "I've passed this to our team ({prio} priority). A person will reply here as soon as they can."
Q_OK_OFFLINE = ("I've logged your request for our team. Nobody is online right now, so the reply may take longer, "
                "but you won't need to repeat yourself. You can also email {contact}.")
Q_FAILED = "I couldn't reach our team just now, so I can't confirm a transfer. Please email {contact} or write again shortly."


@dataclass
class Result:
    reply: str | None  # None => say nothing (a human owns the conversation, duplicate, rate-limited)
    reply_id: int | None
    mode: str  # "ai" | "human" (legacy field used by the web widget)
    duplicate: bool = False
    state: str = "BOT_ACTIVE"
    user_message_id: int | None = None  # the customer's message as persisted (lets clients reconcile optimistic bubbles)


def conv_hash(conv_id: str) -> str:
    return hashlib.sha256(conv_id.encode()).hexdigest()[:12]


def _last_issue(history) -> str | None:
    """The most recent substantive customer message that is not itself a request for a human."""
    from langchain_core.messages import HumanMessage
    for m in reversed(history):
        if isinstance(m, HumanMessage):
            txt = str(m.content)
            lvl, _ = classify_human_request(txt, False, 0)
            if lvl == HumanLevel.NONE and len(txt.split()) >= 4 and not is_smalltalk(txt):
                return txt
    return None


def _mode(state: S) -> str:
    return "human" if state in HUMAN_OWNED else "ai"


async def _log_decision(conv_id: str, d: policy.EscalationDecision, t: policy.Turn, gen: rag.Generation | None, state: S) -> None:
    metrics.inc("decisions_total", decision=d.decision.value, reason=d.reason_code)
    if d.overridden:
        metrics.inc("llm_overrides_total", reason=d.reason_code)
    try:
        async with SessionLocal() as db:
            db.add(DecisionLog(
                conv_hash=conv_hash(conv_id), channel=conv_id.split(":", 1)[0], decision=d.decision.value, reason_code=d.reason_code,
                confidence=d.confidence, llm_decision=d.llm_decision, overridden=d.overridden, human_level=t.human_level.value,
                sensitive=t.sensitive.value if t.sensitive else None, grounded=t.grounded,
                best_distance=gen.best_distance if gen else None, latency_ms=gen.latency_ms if gen else 0,
                tokens_in=gen.tokens_in if gen else 0, tokens_out=gen.tokens_out if gen else 0, state_after=state.value,
                score=d.score, rubric=json.dumps(d.rubric) if d.rubric else None))
            await db.commit()
    except Exception:  # noqa: BLE001  (observability must never break a chat)
        log.exception("decision log failed")


async def _escalate(conv_id: str, d: policy.EscalationDecision, counters: policy.Counters) -> tuple[str | None, S]:
    """Perform the handoff and report ONLY what actually happened."""
    cfg = get_settings()
    prio = d.handoff_priority or "NORMAL"
    base = dict(handoff_reason=d.reason_code, handoff_priority=prio, handoff_summary=mask_pii(d.summary)[:400] if d.summary else None, unresolved_count=counters.unresolved_count,
                human_request_count=counters.human_request_count, failure_count=counters.failure_count, offer_pending=False)
    if not await store.transition(conv_id, S.HANDOFF_REQUESTED, expected=BOT_REPLY_STATES, **base):
        return None, await store.get_state(conv_id)  # a staff member or a concurrent message already changed it
    metrics.inc("handoff_requested_total", reason=d.reason_code)
    try:
        res = await get_queue().enqueue(conv_hash(conv_id), conv_id.split(":", 1)[0], prio, d.reason_code)
    except Exception:  # noqa: BLE001
        log.exception("support queue raised")
        res = EnqueueResult(ok=False)
    if not res.ok:
        metrics.inc("handoff_failed_total")
        return Q_FAILED.format(contact=cfg.support_contact_email), S.HANDOFF_REQUESTED
    from datetime import datetime, timezone
    await store.transition(conv_id, S.HUMAN_QUEUED, expected={S.HANDOFF_REQUESTED}, queued_at=datetime.now(timezone.utc))
    metrics.inc("handoff_queued_total", staff_online=str(res.staff_online).lower())
    text = Q_OK_ONLINE.format(prio=prio.lower()) if res.staff_online else Q_OK_OFFLINE.format(contact=cfg.support_contact_email)
    return text, S.HUMAN_QUEUED


async def _retry_pending_handoff(conv_id: str, conv, user_mid: int | None = None) -> Result:
    """HANDOFF_REQUESTED means the queue never confirmed. Retry on the customer's next message."""
    try:
        res = await get_queue().enqueue(conv_hash(conv_id), conv_id.split(":", 1)[0], conv.handoff_priority or "NORMAL", conv.handoff_reason or "RETRY")
    except Exception:  # noqa: BLE001
        res = EnqueueResult(ok=False)
    cfg = get_settings()
    if res.ok and await store.transition(conv_id, S.HUMAN_QUEUED, expected={S.HANDOFF_REQUESTED}):
        text = Q_OK_ONLINE.format(prio=(conv.handoff_priority or "normal").lower()) if res.staff_online else Q_OK_OFFLINE.format(contact=cfg.support_contact_email)
        rid = await cv.add_message(conv_id, "system", text)
        return Result(text, rid, "human", state=S.HUMAN_QUEUED.value, user_message_id=user_mid)
    failed_text = Q_FAILED.format(contact=cfg.support_contact_email)
    return Result(failed_text, await cv.add_message(conv_id, "system", failed_text), "human", state=S.HANDOFF_REQUESTED.value, user_message_id=user_mid)


async def handle_inbound(conv_id: str, text: str, external_id: str | None = None) -> Result:
    trace_id.set(uuid.uuid4().hex[:8])
    channel = conv_id.split(":", 1)[0]
    metrics.inc("messages_total", channel=channel)
    conv = await cv.get_or_create(conv_id)
    mid = await cv.add_message(conv_id, "customer", text, external_id=external_id)
    if mid is None:
        metrics.inc("duplicates_total", channel=channel)
        log.info("duplicate delivery ignored (%s)", conv_hash(conv_id))
        return Result(None, None, _mode(S(conv.handoff_state)), duplicate=True, state=conv.handoff_state)

    if conv.identity_id:
        from app import identity  # local import: identity imports service locks
        await identity.touch(conv.identity_id)

    if not _conv_limiter.hit(conv_id):
        metrics.inc("rate_limited_total", scope="conversation")
        now = time.monotonic()
        if now - _rate_notified.get(conv_id, -1e9) > get_settings().conv_rate_window:
            _rate_notified[conv_id] = now
            return Result(RATE_NOTICE, await cv.add_message(conv_id, "system", RATE_NOTICE), _mode(S(conv.handoff_state)),
                          state=conv.handoff_state, user_message_id=mid)
        return Result(None, None, _mode(S(conv.handoff_state)), state=conv.handoff_state, user_message_id=mid)

    async with _locks[conv_id]:
        conv = await cv.get_or_create(conv_id)
        state = S(conv.handoff_state)

        if state in (S.RESOLVED, S.CLOSED):  # customer returned after the case ended: fresh bot-handled case
            if await store.transition(conv_id, S.BOT_ACTIVE, unresolved_count=0, human_request_count=0, failure_count=0,
                                      offer_pending=False, handoff_reason=None, handoff_priority=None, queued_at=None, learned=False):
                metrics.inc("conversations_reopened_total")
            conv = await cv.get_or_create(conv_id)
            state = S(conv.handoff_state)

        if state == S.HANDOFF_REQUESTED:
            return await _retry_pending_handoff(conv_id, conv, mid)
        if state in HUMAN_OWNED:  # staff own it: the bot never replies (no hybrid mode)
            metrics.inc("bot_silenced_total")
            return Result(None, None, "human", state=state.value, user_message_id=mid)

        # ---- bot turn -------------------------------------------------------------------------------
        history = await cv.load_history(conv_id, exclude_id=mid, since=cv.identity_cutoff(conv))
        level, substantive = classify_human_request(text, conv.offer_pending, conv.human_request_count)
        sensitive = detect_sensitive(text)
        if detect_injection(text):
            metrics.inc("injection_suspected_total", channel=channel)
            log.warning("possible prompt injection (%s)", conv_hash(conv_id))
        gen: rag.Generation | None = None
        failed = False
        persistent = is_persistent(text, conv.offer_pending, conv.human_request_count)
        triage = level == HumanLevel.FIRM and sensitive is None and not persistent and get_settings().handoff_reasoning
        bare_soft = level == HumanLevel.SOFT and not substantive
        issue_text: str | None = text if substantive else _last_issue(history)
        assessment = None
        if triage:
            # Reasoning protocol: look at the underlying issue before deciding. Any failure here => honour the request.
            if issue_text:
                try:
                    gen = await rag.generate(history, issue_text)
                    assessment = await reasoning.assess(history, issue_text, gen.context_excerpt if gen else "")
                except Exception:  # noqa: BLE001
                    gen, failed = None, True
                    metrics.inc("llm_errors_total")
                    log.exception("triage generation failed")
                metrics.inc("triage_total", outcome="assessed" if assessment else "no_assessment")
        elif sensitive is None and level != HumanLevel.FIRM and not bare_soft:  # decided without the model: don't spend tokens
            try:
                gen = await rag.generate(history, text)
            except Exception:  # noqa: BLE001
                failed = True
                metrics.inc("llm_errors_total")
                log.exception("generation failed")
        turn = policy.Turn(text=text, human_level=level, substantive=substantive, sensitive=sensitive, smalltalk=is_smalltalk(text),
                           counters=policy.Counters(conv.unresolved_count, conv.human_request_count, conv.failure_count, conv.offer_pending),
                           grounded=bool(gen and gen.grounded), llm=gen.output if gen else None, generation_failed=failed,
                           persistent=persistent, underlying_known=bool(issue_text), assessment=assessment)
        decision, counters = policy.decide(turn)

        if decision.decision == policy.Decision.ESCALATE:
            reply, new_state = await _escalate(conv_id, decision, counters)
            await _log_decision(conv_id, decision, turn, gen, new_state)
            if reply is None:
                return Result(None, None, _mode(new_state), state=new_state.value, user_message_id=mid)
        else:
            new_state = S.CLARIFICATION_REQUIRED if decision.decision == policy.Decision.CLARIFY else S.BOT_ACTIVE
            if not await store.apply_bot_turn(conv_id, new_state, unresolved_count=counters.unresolved_count,
                                              human_request_count=counters.human_request_count, failure_count=counters.failure_count,
                                              offer_pending=counters.offer_pending):
                # staff took over while the model was generating: drop the bot's answer
                metrics.inc("bot_reply_discarded_total")
                return Result(None, None, "human", state=(await store.get_state(conv_id)).value, user_message_id=mid)
            reply = decision.response
            await _log_decision(conv_id, decision, turn, gen, new_state)

        reply, flags = sanitize_reply(reply)
        for f in flags:
            metrics.inc("output_filtered_total", kind=f)
        # handoff confirmations/failures are system notices; everything else is the assistant speaking
        rid = await cv.add_message(conv_id, "system" if decision.decision == policy.Decision.ESCALATE else "ai", reply)
        return Result(reply, rid, _mode(new_state), state=new_state.value, user_message_id=mid)
