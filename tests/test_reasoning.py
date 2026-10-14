"""Unit tests for the escalation reasoning protocol (rubric + policy). No database, no model."""
import json

import pytest
from langchain_core.messages import AIMessage

from app.config import get_settings
from app.handoff import policy, reasoning
from app.handoff.policy import Counters, Decision, LLMOutput
from app.handoff.reasoning import Assessment, score
from app.handoff.signals import HumanLevel, is_persistent
from tests.test_policy import llm, turn


def firm(**kw):
    return turn(text="I want to talk to a human, my payout looks wrong", level=HumanLevel.FIRM, **kw)


def test_a_firm_request_alone_is_not_enough_evidence():
    assert score(firm(llm=llm())).total == 3.0


def test_validated_need_for_human_work_escalates():
    a = Assessment(underlying_issue="payout amount", reasons=["ACCOUNT_ACCESS_REQUIRED"], summary="Customer disputes payout amount.")
    d, _ = policy.decide(firm(llm=llm(), assessment=a))
    assert d.decision == Decision.ESCALATE and d.reason_code == "REASONED_ACCOUNT_ACCESS_REQUIRED" and d.handoff_priority == "HIGH"
    assert d.score == 6.0 and "firm_request" in d.rubric and d.summary == "Customer disputes payout amount."


def test_assessor_cannot_invent_no_knowledge_when_documents_exist():
    a = Assessment(reasons=["NO_KNOWLEDGE"])
    assert score(firm(grounded=True, llm=llm(), assessment=a)).total == 3.0  # ignored: backend sees grounded evidence
    assert score(firm(grounded=False, llm=llm(), assessment=a)).total == 5.0  # real evidence gap counts via the backend signal


def test_bot_can_resolve_needs_grounded_confident_evidence():
    a = Assessment(bot_can_resolve=True)
    assert score(firm(grounded=True, llm=llm(confidence=0.9), assessment=a)).total == 1.0
    assert score(firm(grounded=False, llm=llm(), assessment=a)).total == 5.0  # claim ignored without grounding
    assert score(firm(grounded=True, llm=llm(confidence=0.1), assessment=a)).total == 3.0  # and without confidence


def test_distress_alone_never_escalates():
    assert score(firm(llm=llm(), assessment=Assessment(reasons=["EMOTIONAL_DISTRESS"]))).total == 4.0 < get_settings().escalate_score


def test_history_of_failure_counts_as_evidence():
    assert score(firm(llm=llm(), counters=Counters(failure_count=1))).total == 5.0
    assert score(firm(llm=llm(), counters=Counters(unresolved_count=2))).total == 6.0
    d, _ = policy.decide(firm(llm=llm(), counters=Counters(unresolved_count=2)))
    assert d.decision == Decision.ESCALATE and d.reason_code.startswith("REASONED_")


def test_below_threshold_answers_and_offers():
    a = Assessment(bot_can_resolve=True)
    d, c = policy.decide(firm(llm=llm("You are paid weekly."), assessment=a))
    assert d.decision == Decision.RESOLVE and d.reason_code == "TRIAGE_RESOLVED" and "connect me" in d.response and c.offer_pending
    assert d.score == 1.0 and not d.requires_human


def test_unknown_issue_asks_one_question_without_calling_the_model():
    d, c = policy.decide(turn(text="I want to talk to a human", level=HumanLevel.FIRM, substantive=False, known=False, llm=None))
    assert d.decision == Decision.CLARIFY and d.reason_code == "TRIAGE_CLARIFY" and c.offer_pending and c.human_request_count == 1


def test_reasoning_failure_never_traps_the_user():
    d, _ = policy.decide(firm(llm=None, known=True))
    assert d.decision == Decision.ESCALATE and d.reason_code == "EXPLICIT_HUMAN_REQUEST"


def test_persistent_requests_and_switch_bypass_triage(monkeypatch):
    d, _ = policy.decide(firm(llm=llm(), persistent=True))
    assert d.decision == Decision.ESCALATE and d.reason_code == "EXPLICIT_HUMAN_REQUEST" and d.score is None
    monkeypatch.setattr(get_settings(), "handoff_reasoning", False)
    d, _ = policy.decide(firm(llm=llm()))
    assert d.decision == Decision.ESCALATE and d.reason_code == "EXPLICIT_HUMAN_REQUEST"


def test_persistence_rules():
    assert is_persistent("anything", False, 1)  # asked before
    assert is_persistent("yes connect me", True, 0)  # accepted the bot's offer
    assert is_persistent("I don't want a bot", False, 0)  # refuses the bot
    assert not is_persistent("I want to talk to a human", False, 0)
    assert not is_persistent("yes", False, 0)


async def test_assess_filters_invented_reasons_and_fails_closed(monkeypatch):
    class Model:
        def __init__(self, text): self.text = text
        async def ainvoke(self, msgs): return AIMessage(self.text)

    good = json.dumps({"underlying_issue": "x", "reasons": ["JUDGMENT_REQUIRED", "MAKE_UP_A_REASON"], "bot_can_resolve": False, "summary": "s"})
    monkeypatch.setattr(reasoning, "get_chat_model", lambda: Model("<think>..</think>" + good))
    a = await reasoning.assess([], "my video was rejected", "docs")
    assert a.reasons == ["JUDGMENT_REQUIRED"]
    monkeypatch.setattr(reasoning, "get_chat_model", lambda: Model("not json at all"))
    assert await reasoning.assess([], "x", "docs") is None
