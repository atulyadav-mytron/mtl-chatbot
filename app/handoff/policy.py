"""Escalation policy: a pure function from observed signals to a validated decision.

The LLM only *recommends* (LLMOutput). Everything that changes ownership of the conversation is decided
here from deterministic signals, so the model can neither force a transfer nor refuse an explicit,
persistent request for a human. Side effects (queueing, state changes) live in app/service.py.
"""
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.config import get_settings
from app.handoff.reasoning import Assessment, score as rubric_score
from app.handoff.signals import PRIORITY, HumanLevel, Sensitive


class Decision(str, Enum):
    RESOLVE = "RESOLVE"
    CLARIFY = "CLARIFY"
    ESCALATE = "ESCALATE"


class LLMOutput(BaseModel):
    """What the model is asked to return (parsed and validated; anything else is discarded)."""
    answer: str = Field(default="", max_length=4000)
    decision: Literal["RESOLVE", "CLARIFY", "ESCALATE"] = "RESOLVE"
    reason_code: str = Field(default="", max_length=48)
    confidence: float = 0.5

    @field_validator("confidence")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return min(1.0, max(0.0, v))


class EscalationDecision(BaseModel):
    decision: Decision
    reason_code: str
    confidence: float
    requires_human: bool
    recommended_action: str  # ANSWER | ASK_CLARIFYING_QUESTION | OFFER_HUMAN | RETRY_LATER | QUEUE_FOR_HUMAN
    handoff_priority: Literal["LOW", "NORMAL", "HIGH", "URGENT"] | None = None
    response: str = ""  # user-facing text; for ESCALATE it is filled after the queue outcome is known
    llm_decision: str | None = None
    overridden: bool = False  # backend changed what the model recommended
    score: float | None = None  # escalation rubric total (triage turns only)
    rubric: dict[str, float] | None = None
    summary: str | None = None  # staff-facing case summary


@dataclass
class Counters:
    unresolved_count: int = 0
    human_request_count: int = 0
    failure_count: int = 0
    offer_pending: bool = False


@dataclass
class Turn:
    text: str
    human_level: HumanLevel
    substantive: bool
    sensitive: Sensitive | None
    smalltalk: bool
    counters: Counters
    grounded: bool = False
    llm: LLMOutput | None = None
    generation_failed: bool = False
    persistent: bool = False  # repeated / accepted-offer / bot-refusing request: honoured without triage
    underlying_known: bool = True  # we know what the customer actually needs help with
    assessment: "Assessment | None" = None


OFFER = 'If you\'d still like to speak with a person, just reply "connect me".'
T_NO_KNOWLEDGE = "I don't have reliable information on that. Could you tell me a bit more about what you need? " + OFFER
T_LOW_CONFIDENCE = "I'm not fully certain about that, so I don't want to give you wrong information. Could you give me a little more detail? " + OFFER
T_SOFT_BARE = 'I can connect you with our team. Can I help you right away first? Tell me what it\'s about, or reply "connect me" and I\'ll pass you to a person.'
T_TRIAGE_ASK = ('Of course. So the right person can help faster, what is it about? '
                'Or reply "connect me" and I\'ll pass you to our team straight away.')
T_TEMP_FAILURE = "Sorry, I hit a temporary problem answering that. Please send your message again in a moment."


def decide(t: Turn) -> tuple[EscalationDecision, Counters]:
    cfg = get_settings()
    c = t.counters
    new = Counters(c.unresolved_count, c.human_request_count + (1 if t.human_level != HumanLevel.NONE else 0),
                   c.failure_count, False)
    llm = t.llm
    llm_dec = llm.decision if llm else None

    def esc(reason: str, priority: str, conf: float = 1.0) -> tuple[EscalationDecision, Counters]:
        return EscalationDecision(decision=Decision.ESCALATE, reason_code=reason, confidence=conf, requires_human=True,
                                  recommended_action="QUEUE_FOR_HUMAN", handoff_priority=priority, llm_decision=llm_dec,
                                  overridden=(llm_dec is not None and llm_dec != "ESCALATE")), new

    def out(decision: Decision, reason: str, action: str, response: str, conf: float, overridden: bool = False):
        return EscalationDecision(decision=decision, reason_code=reason, confidence=conf, requires_human=False,
                                  recommended_action=action, response=response, llm_decision=llm_dec, overridden=overridden), new

    # 1. Restricted cases always need a person (identity checks, money, legal) - never decided by the model.
    if t.sensitive:
        return esc(f"SENSITIVE_{t.sensitive.value}", PRIORITY[t.sensitive])
    # 2. A firm request for a human. Repeated / accepted-offer / bot-refusing requests are ALWAYS honoured; the model
    #    cannot talk the user out of it. A first request goes through the reasoning protocol (when enabled).
    if t.human_level == HumanLevel.FIRM:
        if t.persistent or not cfg.handoff_reasoning:
            return esc("EXPLICIT_HUMAN_REQUEST", "NORMAL")
        if t.underlying_known and llm is None:  # we could not reason about it (model failure): never trap the user
            return esc("EXPLICIT_HUMAN_REQUEST", "NORMAL", 0.0)
        if not t.underlying_known:  # nothing to reason about yet: one question, with an immediate bypass
            new.offer_pending = True
            return out(Decision.CLARIFY, "TRIAGE_CLARIFY", "ASK_CLARIFYING_QUESTION", T_TRIAGE_ASK, 1.0)
        sc = rubric_score(t)
        if sc.total >= cfg.escalate_score:
            dec, cnt = esc(f"REASONED_{sc.primary}", "HIGH" if sc.primary in ("ACCOUNT_ACCESS_REQUIRED", "AUTHORIZATION_REQUIRED") else "NORMAL", min(1.0, sc.total / 10))
            dec.score, dec.rubric = sc.total, sc.breakdown
            dec.summary = t.assessment.summary if t.assessment and t.assessment.summary else None
            return dec, cnt
        # below the bar: answer what we can, keep the door open
        new.offer_pending = True
        can_answer = t.grounded and llm.decision == "RESOLVE" and llm.confidence >= cfg.confidence_min and llm.answer
        text = f"{llm.answer}\n\n{OFFER}" if can_answer else T_TRIAGE_ASK
        dec, cnt = out(Decision.RESOLVE if can_answer else Decision.CLARIFY, "TRIAGE_RESOLVED" if can_answer else "TRIAGE_CLARIFY",
                       "OFFER_HUMAN" if can_answer else "ASK_CLARIFYING_QUESTION", text, llm.confidence if can_answer else 0.5)
        dec.score, dec.rubric = sc.total, sc.breakdown
        return dec, cnt
    # 3. Casual mention of a human with nothing else to answer: ask what it is about, offer a person.
    if t.human_level == HumanLevel.SOFT and not t.substantive:
        new.offer_pending = True
        return out(Decision.CLARIFY, "HUMAN_MENTION_CLARIFY", "OFFER_HUMAN", T_SOFT_BARE, 1.0)
    # 4. Provider failure: retry-friendly message once, escalate when it keeps failing.
    if t.generation_failed or llm is None:
        new.failure_count = c.failure_count + 1
        if new.failure_count >= 2:
            return esc("TECH_FAILURE", "NORMAL", 0.0)
        return out(Decision.CLARIFY, "TEMP_FAILURE", "RETRY_LATER", T_TEMP_FAILURE, 0.0)
    new.failure_count = 0
    # 5. Greetings and thanks never need retrieval.
    if t.smalltalk and t.human_level == HumanLevel.NONE:
        return out(Decision.RESOLVE, "SMALLTALK", "ANSWER", llm.answer, llm.confidence, llm_dec != "RESOLVE")
    offer = t.human_level == HumanLevel.SOFT

    def unresolved(reason: str, template: str, model_text: str | None):
        new.unresolved_count = c.unresolved_count + 1
        if new.unresolved_count >= cfg.unresolved_escalate_after:
            return esc("REPEATED_UNRESOLVED", "NORMAL", 0.0)
        if new.unresolved_count >= cfg.unresolved_offer_after or offer:
            new.offer_pending = True
            text = model_text or template
            return out(Decision.CLARIFY, reason, "OFFER_HUMAN", text if OFFER in text else f"{text}\n\n{OFFER}", 0.0, True)
        return out(Decision.CLARIFY, reason, "ASK_CLARIFYING_QUESTION", model_text or template, 0.0, llm_dec == "RESOLVE")

    # 6. No authoritative evidence: never let the model answer from thin air.
    if not t.grounded:
        asks_question = llm_dec == "CLARIFY" and llm.answer and len(llm.answer) < 400
        return unresolved("NO_KNOWLEDGE", T_NO_KNOWLEDGE, llm.answer if asks_question else None)
    # 7. Grounded, but the model is unsure.
    if llm.confidence < cfg.confidence_min or llm_dec == "CLARIFY":
        asks_question = llm_dec == "CLARIFY" and llm.answer and len(llm.answer) < 400
        return unresolved("LOW_CONFIDENCE", T_LOW_CONFIDENCE, llm.answer if asks_question else None)
    # 8. Grounded and confident. A model-initiated ESCALATE is not honoured on its own (override logged).
    new.unresolved_count = 0
    text = llm.answer
    if offer:
        new.offer_pending = True
        text = f"{text}\n\n{OFFER}"
    return out(Decision.RESOLVE, "ANSWERED", "OFFER_HUMAN" if offer else "ANSWER", text, llm.confidence, llm_dec == "ESCALATE")
