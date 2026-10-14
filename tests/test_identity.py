"""Verified-email chat history: code verification, restore on another device, 7-day retention, isolation.
Integration tests (real Postgres test DB, mocked mail/AI, ASGI client)."""
import hashlib
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select, text, update

from app import conversations as cv
from app import identity
from app.agent import graph as rag_module
from app.api import identity_routes
from app.api.main import app
from app.channels import email as email_channel
from app.config import get_settings
from app.db import ChatMessage, Conversation, Identity, IdentityCode, KnowledgeBase, SessionLocal
from app.handoff import queue
from tests.helpers import PAY, PERSISTENT, FakeQueue, FakeRag

pytestmark = pytest.mark.usefixtures("db")
ADMIN = {"X-Admin-Token": get_settings().admin_token}
OLD = datetime.now(timezone.utc) - timedelta(days=8)


@pytest.fixture
def mailbox(monkeypatch):
    sent = []

    async def fake_send(to, subject, body):
        sent.append({"to": to, "subject": subject, "body": body, "code": re.search(r"\b(\d{6})\b", body).group(1)})
    monkeypatch.setattr(email_channel, "send_plain", fake_send)
    monkeypatch.setattr(identity, "enabled", lambda: True)
    identity_routes._start_limiter.reset(); identity_routes._verify_limiter.reset()
    from app.api import main
    main._ip_limiter.reset(); main._history_limiter.reset()
    queue.set_queue(FakeQueue())
    monkeypatch.setattr(rag_module, "generate", FakeRag())
    return sent


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def say(c, sid, text_):
    r = await c.post("/api/chat", json={"message": text_, "session_id": sid})
    assert r.status_code == 200, r.text
    return r.json()


async def messages(c, sid):
    return (await c.get(f"/api/chat/{sid}/messages")).json()["messages"]


async def login(c, mailbox, email, sid):
    assert (await c.post("/api/identity/start", json={"email": email})).status_code == 200
    r = await c.post("/api/identity/verify", json={"email": email, "code": mailbox[-1]["code"], "session_id": sid})
    assert r.status_code == 200, r.text
    return r.json()


async def age_all(conv_id, when=OLD):
    async with SessionLocal() as s:
        await s.execute(update(ChatMessage).where(ChatMessage.conversation_id == conv_id).values(created_at=when))
        await s.commit()


# ---- link, restore, cross-device ----------------------------------------------------------------------------------------
async def test_verified_chat_is_saved_and_restored_on_another_device(client, mailbox):
    await say(client, "phone-session-1", "How do I get paid?")
    res = await login(client, mailbox, "Atul@Example.com", "phone-session-1")                 # email is normalised, chat is linked
    assert res["session_id"] == "phone-session-1" and res["email_masked"] == "a***@example.com" and res["retention_days"] == 7
    assert mailbox[0]["to"] == "atul@example.com" and "7 days" in mailbox[0]["body"]
    assert (await client.get("/api/identity/status", params={"session_id": "phone-session-1"})).json()["verified"] is True

    await say(client, "laptop-session-2", "Hello from my laptop")                              # new device, anonymous so far
    res2 = await login(client, mailbox, "atul@example.com", "laptop-session-2")                # same email, new code
    assert res2["session_id"] == "phone-session-1"                                             # widget switches to the saved conversation
    got = [(m["sender_type"], m["content"][:20]) for m in await messages(client, "phone-session-1")]
    assert got == [("user", "How do I get paid?"), ("assistant", PAY[:20]), ("user", "Hello from my laptop"), ("assistant", PAY[:20])]
    assert await messages(client, "laptop-session-2") == []                                    # the merged-away session is empty
    async with SessionLocal() as s:
        assert list(await s.scalars(select(Conversation.id))) == ["web:phone-session-1"]
        seqs = list(await s.scalars(select(ChatMessage.seq).order_by(ChatMessage.seq)))
    assert seqs == [1, 2, 3, 4]                                                                # one clean sequence after the merge


async def test_open_handoff_survives_a_merge(client, mailbox):
    await say(client, "old-device-aaaa", "How do I get paid?")
    await login(client, mailbox, "u@example.com", "old-device-aaaa")
    await say(client, "new-device-bbbb", PERSISTENT)                                           # human requested on the new device
    await login(client, mailbox, "u@example.com", "new-device-bbbb")
    async with SessionLocal() as s:
        c = await s.get(Conversation, "web:old-device-aaaa")
    assert c.handoff_state == "HUMAN_QUEUED" and c.needs_human                                 # the request is not lost


async def test_another_persons_browser_chat_is_never_merged(client, mailbox):
    await say(client, "shared-computer-1", "My private question, ALICE-ONLY")
    await login(client, mailbox, "alice@example.com", "shared-computer-1")
    await say(client, "bobs-phone-0001", "How do I get paid?")
    bob = await login(client, mailbox, "bob@example.com", "bobs-phone-0001")
    await login(client, mailbox, "bob@example.com", "shared-computer-1")                       # Bob verifies on Alice's browser
    for sid in (bob["session_id"], "bobs-phone-0001"):
        assert all("ALICE" not in m["content"] for m in await messages(client, sid))
    assert any("ALICE" in m["content"] for m in await messages(client, "shared-computer-1"))   # Alice's chat is intact and still hers
    async with SessionLocal() as s:
        owner = await s.scalar(select(Conversation.identity_id).where(Conversation.id == "web:shared-computer-1"))
        alice = await s.scalar(select(Identity.id).where(Identity.email == "alice@example.com"))
    assert owner == alice


# ---- code security -------------------------------------------------------------------------------------------------------------
async def test_wrong_codes_are_limited_and_codes_are_single_use(client, mailbox):
    await client.post("/api/identity/start", json={"email": "x@example.com"})
    good = mailbox[-1]["code"]
    bad = "000000" if good != "000000" else "111111"
    for _ in range(5):
        assert (await client.post("/api/identity/verify", json={"email": "x@example.com", "code": bad})).status_code == 400
    assert (await client.post("/api/identity/verify", json={"email": "x@example.com", "code": good})).status_code == 400   # locked out
    await client.post("/api/identity/start", json={"email": "y@example.com"})
    ok = {"email": "y@example.com", "code": mailbox[-1]["code"]}
    assert (await client.post("/api/identity/verify", json=ok)).status_code == 200
    assert (await client.post("/api/identity/verify", json=ok)).status_code == 400            # a used code cannot be replayed


async def test_expired_and_malformed_codes_are_rejected(client, mailbox):
    await client.post("/api/identity/start", json={"email": "e@example.com"})
    async with SessionLocal() as s:
        await s.execute(update(IdentityCode).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await s.commit()
    assert (await client.post("/api/identity/verify", json={"email": "e@example.com", "code": mailbox[-1]["code"]})).status_code == 400
    for bad in ("12345", "abcdef", "1234567", ""):
        assert (await client.post("/api/identity/verify", json={"email": "e@example.com", "code": bad})).status_code == 400
    async with SessionLocal() as s:  # only an HMAC is stored, never the code
        assert all(mailbox[-1]["code"] not in h for h in await s.scalars(select(IdentityCode.code_hash)))


async def test_no_account_enumeration_and_mail_bombing_limits(client, mailbox, monkeypatch):
    a = (await client.post("/api/identity/start", json={"email": "known@example.com"})).json()
    async def nobody(email): return False
    monkeypatch.setattr(identity, "is_registered", nobody)
    b = (await client.post("/api/identity/start", json={"email": "unregistered@example.com"})).json()
    assert a == b and len(mailbox) == 1                                                        # same answer, but no mail for the unregistered address
    monkeypatch.undo()
    monkeypatch.setattr(identity, "enabled", lambda: True)
    async def fake_send(to, subject, body): mailbox.append({"to": to, "code": re.search(r"\b(\d{6})\b", body).group(1)})
    monkeypatch.setattr(email_channel, "send_plain", fake_send)
    mailbox.clear()
    for _ in range(6):                                                                          # per-address hourly cap
        assert (await client.post("/api/identity/start", json={"email": "spam@example.com"})).status_code == 200
    assert len(mailbox) == 3
    identity_routes._start_limiter.reset()
    for i in range(10):
        await client.post("/api/identity/start", json={"email": f"u{i}@example.com"})
    assert (await client.post("/api/identity/start", json={"email": "one-more@example.com"})).status_code == 429   # per-IP cap
    assert (await client.post("/api/identity/start", json={"email": "not-an-email"})).status_code == 422


async def test_feature_is_off_without_mail_or_secret(client, monkeypatch):
    monkeypatch.setattr(identity, "enabled", lambda: False)
    assert (await client.post("/api/identity/start", json={"email": "a@example.com"})).status_code == 503
    assert (await client.post("/api/identity/verify", json={"email": "a@example.com", "code": "123456"})).status_code == 503


# ---- 7-day retention -----------------------------------------------------------------------------------------------------------
async def test_expired_messages_vanish_immediately_for_verified_users_only(client, mailbox):
    await say(client, "verified-sess-01", "How do I get paid?")
    await login(client, mailbox, "r@example.com", "verified-sess-01")
    await age_all("web:verified-sess-01", OLD)                                                 # 8 days old: past the window
    await say(client, "verified-sess-01", "a fresh message")                                   # inside the window
    assert [m["content"] for m in await messages(client, "verified-sess-01")][:1] == ["a fresh message"]
    await say(client, "anonymous-sess-01", "How do I get paid?")
    await age_all("web:anonymous-sess-01", OLD)
    assert len(await messages(client, "anonymous-sess-01")) == 2                               # anonymous chats keep the previous behaviour
    listing = (await client.get("/admin/api/conversations", params={"scope": "all"}, headers=ADMIN)).json()
    assert {c["id"]: c["email"] for c in listing}["web:verified-sess-01"] == "r@example.com"
    staff_view = (await client.get("/admin/api/conversations/web:verified-sess-01/messages", headers=ADMIN)).json()
    assert [m["content"] for m in staff_view][:1] == ["a fresh message"]                       # staff cannot see expired data either


async def test_purge_physically_deletes_expired_data_and_nothing_else(client, mailbox):
    await say(client, "verified-sess-02", "How do I get paid?")
    await login(client, mailbox, "p@example.com", "verified-sess-02")
    await say(client, "verified-sess-02", "second message")
    await say(client, "anonymous-sess-02", "How do I get paid?")
    await say(client, "stale-verified-03", "old topic")
    await login(client, mailbox, "stale@example.com", "stale-verified-03")
    await age_all("web:anonymous-sess-02", OLD)
    async with SessionLocal() as s:  # the first two messages of the live verified chat age out; the stale user is wholly inactive
        ids = list(await s.scalars(select(ChatMessage.id).where(ChatMessage.conversation_id == "web:verified-sess-02").order_by(ChatMessage.seq).limit(2)))
        await s.execute(update(ChatMessage).where(ChatMessage.id.in_(ids)).values(created_at=OLD))
        await s.execute(update(ChatMessage).where(ChatMessage.conversation_id == "web:stale-verified-03").values(created_at=OLD))
        await s.execute(update(Conversation).where(Conversation.id == "web:stale-verified-03").values(updated_at=OLD))
        await s.execute(update(Identity).where(Identity.email == "stale@example.com").values(last_seen_at=OLD))
        s.add(KnowledgeBase(source="human_handoff", content="learned", content_hash="h1", meta={"conversation": hashlib.sha256(b"web:verified-sess-02").hexdigest()[:12]},
                            embedding=[0.1] * get_settings().embedding_dim))
        await s.execute(update(Conversation).where(Conversation.id == "web:verified-sess-02").values(learned=True))
        await s.commit()
    out = await identity.purge_expired()
    assert out["messages"] >= 4 and out["conversations"] == 1 and out["identities"] == 1 and out["knowledge_chunks"] == 1
    async with SessionLocal() as s:
        left = dict((await s.execute(text("select conversation_id, count(*) from messages group by 1"))).all())
        emails = set(await s.scalars(select(Identity.email)))
        convs = set(await s.scalars(select(Conversation.id)))
    assert left == {"web:verified-sess-02": 2, "web:anonymous-sess-02": 2}                     # live verified chat keeps its fresh half; anonymous untouched
    assert "web:stale-verified-03" not in convs and emails == {"p@example.com"}
    assert await identity.purge_expired() == {"messages": 0, "conversations": 0, "identities": 0, "knowledge_chunks": 0}   # idempotent


async def test_learning_from_verified_chats_is_refused(client, mailbox):
    await say(client, "verified-sess-04", "How do I get paid?")
    await login(client, mailbox, "l@example.com", "verified-sess-04")
    r = await client.post("/admin/api/conversations/web:verified-sess-04/resolve", json={"learn": True}, headers=ADMIN)
    assert r.status_code == 409


# ---- user-initiated erasure ----------------------------------------------------------------------------------------------------
async def test_user_can_delete_their_saved_history(client, mailbox):
    await say(client, "verified-sess-05", "How do I get paid?")
    await login(client, mailbox, "d@example.com", "verified-sess-05")
    assert (await client.post("/api/identity/delete", json={"session_id": "anonymous-never"})).status_code == 404   # only verified owners can
    out = (await client.post("/api/identity/delete", json={"session_id": "verified-sess-05"})).json()
    assert out["conversations"] == 1 and out["messages"] == 2
    async with SessionLocal() as s:
        assert not list(await s.scalars(select(Identity.id))) and not list(await s.scalars(select(IdentityCode.id)))
    assert await messages(client, "verified-sess-05") == []


# ---- website login (token verified against the contributor API) -------------------------------------------------------------
@pytest.fixture
def site_api(monkeypatch):
    """Fake contributor API: token 'good-<email>' is valid for <email>."""
    monkeypatch.setattr(get_settings(), "contributor_api_url", "http://contrib.test")

    class FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): ...
        async def get(self, url, headers=None):
            tok = (headers or {}).get("Authorization", "")[7:]
            ok = url == "http://contrib.test/v2/me" and tok.startswith("good-")
            return httpx.Response(200 if ok else 401, json={"personal_email": tok[5:]} if ok else {}, request=httpx.Request("GET", url))
    monkeypatch.setattr(identity.httpx, "AsyncClient", FakeClient)
    identity_routes._verify_limiter.reset()


async def test_site_login_links_and_restores_chat(client, mailbox, site_api):
    await say(client, "s1", "hello from phone")
    r = await client.post("/api/identity/site-login", json={"session_id": "s1"}, headers={"Authorization": "Bearer good-a@x.com"})
    assert r.status_code == 200 and r.json()["session_id"] == "s1" and r.json()["email_masked"].startswith("a***@")
    # same person on another device: lands in the same conversation
    r2 = await client.post("/api/identity/site-login", json={"session_id": "s2"}, headers={"Authorization": "Bearer good-a@x.com"})
    assert r2.json()["session_id"] == "s1"
    assert any("hello from phone" in m["content"] for m in await messages(client, "s1"))


async def test_site_login_rejects_bad_token_and_isolates_users(client, mailbox, site_api):
    assert (await client.post("/api/identity/site-login", json={}, headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await client.post("/api/identity/site-login", json={})).status_code == 401
    await client.post("/api/identity/site-login", json={"session_id": "sa"}, headers={"Authorization": "Bearer good-a@x.com"})
    r = await client.post("/api/identity/site-login", json={"session_id": "sa"}, headers={"Authorization": "Bearer good-b@x.com"})
    assert r.json()["session_id"] != "sa"  # a shared browser never merges one person's chat into another's
