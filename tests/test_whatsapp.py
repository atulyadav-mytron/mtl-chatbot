import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.channels import whatsapp as wa

PAYLOAD = {"entry": [{"changes": [{"value": {"messages": [
    {"id": "wamid.1", "from": "918431128467", "type": "text", "text": {"body": " How do I get paid? "}},
    {"id": "wamid.2", "from": "918431128467", "type": "image", "image": {"id": "x"}},
    {"id": "wamid.3", "from": "918431128467", "type": "interactive", "interactive": {"button_reply": {"title": "Yes"}}},
]}}]}, {"changes": [{"value": {"statuses": [{"id": "wamid.1", "status": "delivered"}]}}]}]}


def sign(raw: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def test_extract_messages():
    msgs = wa.extract_messages(PAYLOAD)
    assert [m["id"] for m in msgs] == ["wamid.1", "wamid.2", "wamid.3"]  # statuses ignored
    assert msgs[0]["text"] == "How do I get paid?" and msgs[1]["text"] is None and msgs[2]["text"] == "Yes"


def test_signature():
    raw = json.dumps(PAYLOAD).encode()
    assert wa.verify_signature(raw, sign(raw, "s3cret"), "s3cret")
    assert not wa.verify_signature(raw, sign(raw, "other"), "s3cret")
    assert not wa.verify_signature(raw, "garbage", "s3cret")
    assert not wa.verify_signature(raw, sign(raw, ""), "")  # unset secret never validates


def test_conv_id_hides_number():
    cid = wa.conv_id_for("918431128467")
    assert "8431" not in cid and cid == wa.conv_id_for("918431128467")


def test_chunking():
    parts = wa._chunks("word " * 3000)
    assert len(parts) > 1 and all(len(p) <= wa.MAX_LEN for p in parts)


def test_webhook_handshake_and_auth(monkeypatch):
    from fastapi import FastAPI
    from app.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_verify_token", "vt")
    monkeypatch.setattr(s, "whatsapp_app_secret", "s3cret")
    app = FastAPI(); app.include_router(wa.router); 
    c = TestClient(app)
    ok = c.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "12345"})
    assert ok.status_code == 200 and ok.text == "12345"
    assert c.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "1"}).status_code == 403
    assert c.post("/whatsapp/webhook", content=b"{}", headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 403
    monkeypatch.setattr(wa, "handle_message", lambda *a: _noop())
    raw = json.dumps({"entry": []}).encode()
    assert c.post("/whatsapp/webhook", content=raw, headers={"X-Hub-Signature-256": sign(raw, "s3cret")}).status_code == 200


async def _noop(): return None


async def test_dedupe_and_unsupported(monkeypatch):
    posted, handled = [], []
    async def fake_post(p): posted.append(p)
    async def fake_remember(cid, wa_id): pass
    async def fake_inbound(cid, text, external_id=None):
        from app.service import Result
        handled.append(text); return Result("ans", 1, "ai")
    async def fake_send(cid, text): posted.append(("send", text))
    monkeypatch.setattr(wa, "_post", fake_post); monkeypatch.setattr(wa, "_remember_contact", fake_remember)
    monkeypatch.setattr(wa, "handle_inbound", fake_inbound); monkeypatch.setattr(wa, "send_reply", fake_send)
    wa._seen.clear(); wa._hits.clear()
    text_msg = {"id": "w1", "from": "9199", "text": "hi"}
    await wa.handle_message(text_msg)
    await wa.handle_message(text_msg)  # Meta retry -> ignored
    await wa.handle_message({"id": "w2", "from": "9199", "text": None})
    assert handled == ["hi"] and ("send", "ans") in posted
    assert any(isinstance(p, dict) and p.get("text", {}).get("body") == wa.UNSUPPORTED for p in posted)
