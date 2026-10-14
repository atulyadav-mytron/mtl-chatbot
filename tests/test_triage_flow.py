"""Integration tests for the reasoning protocol (real Postgres test DB, mocked model/assessor/queue)."""
import json

import pytest
from sqlalchemy import select

from app import service
from app.agent import graph as rag_module
from app.db import DecisionLog, SessionLocal
from app.handoff import queue
from app.handoff.reasoning import Assessment
from app.service import handle_inbound
from tests.helpers import PAY, FakeQueue, FakeRag, gen
from tests.test_handoff_flow import conv, msgs

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
def rag(monkeypatch):
    fake = FakeRag()
    monkeypatch.setattr(rag_module, "generate", fake)
    return fake


@pytest.fixture
def assessor(monkeypatch):
    class A:
        result = Assessment()
        calls = []

        async def __call__(self, history, issue, excerpt):
            self.calls.append(issue)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
    a = A()
    a.calls = []
    monkeypatch.setattr(service.reasoning, "assess", a)
    return a


@pytest.fixture
def q():
    fq = FakeQueue()
    queue.set_queue(fq)
    return fq


async def test_bare_request_asks_one_question_then_second_request_is_honoured(rag, assessor, q):
    r1 = await handle_inbound("web:a", "I want to talk to a human")
    assert "what is it about" in r1.reply and not q.calls and not rag.calls and not assessor.calls
    assert (await conv("web:a")).handoff_state == "CLARIFICATION_REQUIRED"
    r2 = await handle_inbound("web:a", "I want to talk to a human")  # insists again => no more triage
    assert (await conv("web:a")).handoff_state == "HUMAN_QUEUED" and "passed this to our team" in r2.reply
    assert (await conv("web:a")).handoff_reason == "EXPLICIT_HUMAN_REQUEST"


async def test_request_the_bot_can_actually_resolve_gets_an_answer_and_an_offer(rag, assessor, q):
    assessor.result = Assessment(underlying_issue="how payouts work", bot_can_resolve=True)
    r = await handle_inbound("web:b", "I want to talk to a human, how do I get paid?")
    assert PAY in r.reply and 'reply "connect me"' in r.reply and not q.calls
    assert (await conv("web:b")).handoff_state == "BOT_ACTIVE"
    r2 = await handle_inbound("web:b", "no, I want a human")  # second request => honoured
    assert (await conv("web:b")).handoff_state == "HUMAN_QUEUED" and len(q.calls) == 1
    async with SessionLocal() as s:
        first = (await s.scalars(select(DecisionLog).order_by(DecisionLog.id))).first()
    assert first.reason_code == "TRIAGE_RESOLVED" and first.score == 1.0 and json.loads(first.rubric)["bot_can_resolve"] == -2.0


async def test_validated_need_escalates_on_first_request_with_summary(rag, assessor, q):
    rag.result = gen("I can't see your account.", grounded=False, confidence=0.3, decision="CLARIFY")
    assessor.result = Assessment(underlying_issue="payout amount wrong", reasons=["ACCOUNT_ACCESS_REQUIRED"],
                                 summary="Customer says last payout is short. Reach them on +91 98765 43210.")
    r = await handle_inbound("web:c", "I want to talk to a human, my payout for last month is too low")
    c = await conv("web:c")
    assert c.handoff_state == "HUMAN_QUEUED" and c.handoff_reason == "REASONED_ACCOUNT_ACCESS_REQUIRED" and c.handoff_priority == "HIGH"
    assert "98765" not in c.handoff_summary and "payout is short" in c.handoff_summary  # PII-masked staff summary
    async with SessionLocal() as s:
        row = (await s.scalars(select(DecisionLog))).one()
    assert row.score >= 5 and "needs_human_judgement:ACCOUNT_ACCESS_REQUIRED" in json.loads(row.rubric)


async def test_earlier_failed_attempts_count_as_evidence(rag, assessor, q):
    rag.result = gen("Which device do you use?", grounded=False, confidence=0.3, decision="CLARIFY")
    await handle_inbound("web:d", "My recordings keep failing to upload from the app")  # unresolved turn #1
    assert not q.calls
    await handle_inbound("web:d", "I want to talk to a human")  # bare: the issue is found in the history
    c = await conv("web:d")
    assert c.handoff_state == "HUMAN_QUEUED" and c.handoff_reason.startswith("REASONED_")
    assert any("recordings keep failing" in call for call in assessor.calls)


@pytest.mark.parametrize("failure", ["assessor", "generation"])
async def test_reasoning_failure_honours_the_request(rag, assessor, q, failure):
    if failure == "assessor":
        assessor.result = RuntimeError("assessor down")  # raises inside the triage block
    else:
        rag.result = TimeoutError("model down")
    await handle_inbound("web:e", "I want to talk to a human, my video was rejected unfairly")
    c = await conv("web:e")
    assert c.handoff_state == "HUMAN_QUEUED" and c.handoff_reason == "EXPLICIT_HUMAN_REQUEST" and len(q.calls) == 1


async def test_assessor_returning_nothing_does_not_block_the_request_for_a_hard_case(rag, assessor, q):
    rag.result = gen("x", grounded=False, confidence=0.2, decision="CLARIFY")
    assessor.result = Assessment()  # no reasons at all; but no document answers it: 3 + 2 = 5
    await handle_inbound("web:f", "I want to talk to a human about my visa sponsorship letter")
    assert (await conv("web:f")).handoff_state == "HUMAN_QUEUED"


async def test_sensitive_topics_skip_triage_entirely(rag, assessor, q):
    await handle_inbound("web:g", "I want to talk to a human, my account was hacked")
    assert (await conv("web:g")).handoff_reason == "SENSITIVE_SECURITY" and not rag.calls and not assessor.calls


async def test_same_triage_on_every_channel(rag, assessor, q):
    states = set()
    for ch in ["web", "telegram", "email", "whatsapp"]:
        await handle_inbound(f"{ch}:t", "I want to talk to a human")
        c = await conv(f"{ch}:t")
        states.add((c.handoff_state, c.offer_pending))
    assert states == {("CLARIFICATION_REQUIRED", True)}
