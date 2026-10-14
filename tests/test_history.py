"""Conversation history: one persisted history for user / assistant / human agent / system, served by ONE endpoint.
Integration tests (real Postgres test DB, mocked model, ASGI client). The widget itself is verified in a browser, not here."""
import asyncio

import httpx
import pytest
from sqlalchemy import select, text

from app import conversations as cv
from app.agent import graph as rag_module
from app.api.main import app
from app.config import get_settings
from app.db import ChatMessage, Conversation, SessionLocal
from app.handoff import queue
from app.migrations import MIGRATIONS, run_migrations
from tests.helpers import PAY, PERSISTENT, FakeQueue, FakeRag, gen

pytestmark = pytest.mark.usefixtures("db")
ADMIN = {"X-Admin-Token": get_settings().admin_token}


@pytest.fixture
def rag(monkeypatch):
    fake = FakeRag()
    monkeypatch.setattr(rag_module, "generate", fake)
    return fake


@pytest.fixture(autouse=True)
def q():
    fq = FakeQueue()
    queue.set_queue(fq)
    from app.api import main
    main._ip_limiter.reset()
    main._history_limiter.reset()
    return fq


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def say(c, sid, text, cid=None):
    r = await c.post("/api/chat", json={"message": text, "session_id": sid, **({"client_msg_id": cid} if cid else {})})
    assert r.status_code == 200, r.text
    return r.json()


async def history(c, sid, **params):
    r = await c.get(f"/api/chat/{sid}/messages", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def staff(c, sid, text, name="Atul"):
    r = await c.post(f"/admin/api/conversations/web:{sid}/reply", json={"text": text, "staff_name": name}, headers=ADMIN)
    assert r.status_code == 200, r.text


def shape(msgs):
    return [(m["sender_type"], m["content"][:24]) for m in msgs]


# ---- the complete workflow (items 1-9) ---------------------------------------------------------------------------
async def test_full_conversation_survives_refresh_in_order_without_duplicates(client, rag):
    sid = "sess-aaaaaaaaaaaa"
    await say(client, sid, "How do I get paid?")                              # 1 user, 2 AI replies
    await say(client, sid, PERSISTENT)                                         # handoff -> system notice
    await staff(client, sid, "Hi, this is Atul from the team.")                # 3-4 human takes over and replies
    silent = await say(client, sid, "thanks, one more question")               # 5 user writes again; bot stays silent
    assert silent["reply"] is None

    page = await history(client, sid)                                          # 6-7 "page refresh": whole history, in order
    assert shape(page["messages"]) == [(k, v[:24]) for k, v in [
        ("user", "How do I get paid?"), ("assistant", PAY), ("user", PERSISTENT),
        ("system", "I've logged your request for our team."), ("human_agent", "Hi, this is Atul from the team."), ("user", "thanks, one more question")]]
    seqs = [m["seq"] for m in page["messages"]]
    assert seqs == sorted(seqs) == list(range(1, 7)) and len({m["id"] for m in page["messages"]}) == 6
    assert page["messages"][4]["sender_name"] == "Atul" and page["mode"] == "human"
    assert not page["has_more_before"] and not page["has_more_after"]

    last = seqs[-1]                                                            # 8 new messages appear without a refresh
    await staff(client, sid, "I'm checking your account now.")
    new = await history(client, sid, after_seq=last)
    assert shape(new["messages"]) == [("human_agent", "I'm checking your account"[:24])]
    resume = await client.post(f"/admin/api/conversations/web:{sid}/resume", headers=ADMIN)
    assert resume.status_code == 200
    await say(client, sid, "and the minimum payout?")
    new = await history(client, sid, after_seq=last)
    assert [m["sender_type"] for m in new["messages"]] == ["human_agent", "user", "assistant"]  # AI replies again after resume

    again = await history(client, sid)                                         # 9 refreshing again: identical, no duplicates
    assert again["messages"][:6] == page["messages"]
    assert len(again["messages"]) == 9 and len({m["id"] for m in again["messages"]}) == 9
    assert (await history(client, sid))["messages"] == again["messages"]


async def test_reopening_or_refreshing_never_creates_a_new_conversation(client, rag):
    sid = "sess-bbbbbbbbbbbb"
    await say(client, sid, "How do I get paid?")
    for _ in range(3):  # widget close/reopen and page refresh = more GETs with the same session id
        await history(client, sid)
    await say(client, sid, "and the minimum?")  # same session id keeps appending to the same conversation
    async with SessionLocal() as s:
        convs = list(await s.scalars(select(Conversation.id)))
    assert convs == [f"web:{sid}"] and len((await history(client, sid))["messages"]) == 4


async def test_post_response_returns_the_persisted_messages_for_reconciliation(client, rag):
    sid = "sess-cccccccccccc"
    r = await say(client, sid, "How do I get paid?", cid="abc123")
    assert [m["sender_type"] for m in r["messages"]] == ["user", "assistant"] and r["user_message_id"] == r["messages"][0]["id"]
    assert r["messages"][0]["metadata"] == {"client_msg_id": "abc123"} and r["reply_id"] == r["messages"][1]["id"]
    retry = await say(client, sid, "How do I get paid?", cid="abc123")  # network retry with the same client id: no duplicate row
    assert retry["messages"] == [] and len((await history(client, sid))["messages"]) == 2


# ---- ordering, pagination, concurrency ---------------------------------------------------------------------------
async def test_sequence_numbers_are_gapless_and_follow_commit_order_under_concurrency():
    await cv.get_or_create("web:race")
    ids = await asyncio.gather(*[cv.add_message("web:race", "customer", f"m{i}") for i in range(25)])
    dup = await asyncio.gather(*[cv.add_message("web:race", "customer", "same", external_id="x:1") for _ in range(5)])
    assert sum(1 for d in dup if d is not None) == 1  # exactly one of five identical deliveries is stored
    async with SessionLocal() as s:
        rows = list(await s.scalars(select(ChatMessage).where(ChatMessage.conversation_id == "web:race").order_by(ChatMessage.seq)))
        last = (await s.get(Conversation, "web:race")).last_seq
    assert [r.seq for r in rows] == list(range(1, 27)) and last == 26  # duplicates did not consume sequence numbers
    assert all(i is not None for i in ids)


async def test_pagination_reaches_every_message_exactly_once(client):
    sid = "sess-pagination1"
    await cv.get_or_create(f"web:{sid}")
    for i in range(130):
        await cv.add_message(f"web:{sid}", ["customer", "ai", "human"][i % 3], f"message {i}")
    latest = await history(client, sid, limit=50)
    assert len(latest["messages"]) == 50 and latest["has_more_before"] and latest["messages"][-1]["content"] == "message 129"
    collected, cursor, guard = list(latest["messages"]), latest["messages"][0]["seq"], 0
    while True:  # walk backwards to the very first message
        older = await history(client, sid, before_seq=cursor, limit=50)
        collected = older["messages"] + collected
        guard += 1
        if not older["has_more_before"] or guard > 10:
            break
        cursor = older["messages"][0]["seq"]
    assert [m["content"] for m in collected] == [f"message {i}" for i in range(130)]  # complete, ordered, no duplicates
    walk, cursor = [], 0                                                                 # and forwards (polling / reconnect recovery)
    while True:
        nxt = await history(client, sid, after_seq=cursor, limit=40)
        walk += nxt["messages"]
        if not nxt["has_more_after"]:
            break
        cursor = nxt["messages"][-1]["seq"]
    assert [m["content"] for m in walk] == [f"message {i}" for i in range(130)]


# ---- isolation and what must never reach the customer ---------------------------------------------------------------
async def test_customers_cannot_see_each_others_conversations(client, rag):
    await say(client, "sess-alice-0001", "My code is ALICE-SECRET. How do I get paid?")
    await say(client, "sess-bob-000001", "How do I get paid?")
    bob = await history(client, "sess-bob-000001")
    assert all("ALICE" not in m["content"] for m in bob["messages"]) and len(bob["messages"]) == 2
    assert (await history(client, "sess-unknown-xyz"))["messages"] == []           # unknown session: empty, not an error that leaks existence
    assert (await client.get("/api/chat/bad session!/messages")).status_code == 404
    assert (await client.get("/api/chat/sess-alice-0001/messages", params={"after_seq": 1, "before_seq": 5})).status_code == 400
    assert (await client.get("/api/chat/sess-alice-0001/messages", params={"limit": 500})).status_code == 422
    assert all(m["conversation_id"] == "sess-alice-0001" for m in (await history(client, "sess-alice-0001"))["messages"])


async def test_internal_messages_and_private_fields_never_reach_the_customer(client, rag):
    sid = "sess-internal-01"
    await say(client, sid, PERSISTENT)
    await cv.add_message(f"web:{sid}", "human", "INTERNAL: customer seems upset, offer refund", staff_name="Atul", visibility="internal")
    await staff(client, sid, "Hello, I'm here to help.")
    body = (await client.get(f"/api/chat/{sid}/messages")).text
    assert "INTERNAL" not in body and "seems upset" not in body
    msg = [m for m in (await history(client, sid))["messages"] if m["sender_type"] == "human_agent"][0]
    assert set(msg) == {"id", "seq", "conversation_id", "sender_type", "sender_id", "sender_name", "content", "created_at", "status", "metadata"}
    assert msg["sender_id"] is None and "external_id" not in msg and "visibility" not in msg
    legacy = (await client.get(f"/api/chat/{sid}/updates")).text
    assert "INTERNAL" not in legacy
    assert "INTERNAL" in (await client.get(f"/admin/api/conversations/web:{sid}/messages", headers=ADMIN)).text  # staff still see it
    assert all("INTERNAL" not in str(m.content) for m in await cv.load_history(f"web:{sid}"))  # and the model never sees it
    assert (await client.get(f"/api/chat/{sid}/messages")).status_code == 200


async def test_system_notice_for_a_failed_handoff_is_persisted_and_visible(client, rag):
    queue.set_queue(FakeQueue(ok=False))
    sid = "sess-failedhand01"
    r = await say(client, sid, PERSISTENT)
    assert "couldn't reach our team" in r["reply"]
    page = await history(client, sid)  # after a refresh the user still sees what they were told
    assert [m["sender_type"] for m in page["messages"]] == ["user", "system"] and "couldn't reach" in page["messages"][1]["content"]


# ---- migration: existing conversations are numbered in their original order, nothing is deleted ---------------------------
async def test_migration_backfills_sequence_numbers_without_losing_or_reordering_messages():
    await cv.get_or_create("web:old1")
    await cv.get_or_create("web:old2")
    async with SessionLocal() as s:
        for conv in ("web:old1", "web:old2"):
            for i in range(3):
                await s.execute(text("INSERT INTO messages (conversation_id, sender, content, seq) VALUES (:c, 'customer', :t, NULL)"), {"c": conv, "t": f"{conv}-{i}"})
        await s.execute(text("UPDATE conversations SET last_seq = 0"))
        await s.execute(text("DROP INDEX IF EXISTS uq_messages_conv_seq"))
        await s.execute(text("DELETE FROM schema_migrations WHERE id = '004_message_sequence_and_visibility'"))
        await s.commit()
    from app.db import engine
    assert await run_migrations(engine) == ["004_message_sequence_and_visibility"]
    async with SessionLocal() as s:
        rows = (await s.execute(text("SELECT conversation_id, content, seq FROM messages ORDER BY conversation_id, seq"))).all()
        lasts = dict((await s.execute(text("SELECT id, last_seq FROM conversations"))).all())
    assert [(r[1], r[2]) for r in rows if r[0] == "web:old1"] == [("web:old1-0", 1), ("web:old1-1", 2), ("web:old1-2", 3)]
    assert len(rows) == 6 and lasts["web:old1"] == 3 and lasts["web:old2"] == 3
    assert await run_migrations(engine) == []  # idempotent
    assert any(m[0] == "004_message_sequence_and_visibility" for m in MIGRATIONS)
