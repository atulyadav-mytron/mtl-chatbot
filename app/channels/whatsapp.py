"""WhatsApp Cloud API (Meta) channel.

Inbound : Meta POSTs to /whatsapp/webhook (GET on the same path is the one-time verification handshake).
Outbound: Graph API  POST /{phone_number_id}/messages.
Conversation id is "whatsapp:<hash of phone>"; the real number lives in channel_contacts, so the admin
inbox and logs never show phone numbers.

WhatsApp rule: free-form replies are only allowed within 24h of the customer's last message. Outside
that window only an approved *template* can be sent (WHATSAPP_REENGAGE_TEMPLATE), otherwise WindowClosed.
"""
import asyncio
import hashlib
import hmac
import logging
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app import conversations as cv
from app.config import get_settings
from app.db import ChannelContact, ChatMessage, SessionLocal
from app.service import handle_inbound

log = logging.getLogger("whatsapp")
router = APIRouter()
MAX_LEN = 4096
WINDOW = timedelta(hours=24)
MAX_PER_HOUR = 30
_seen: deque[str] = deque(maxlen=1000)  # wamids; Meta retries unacknowledged webhooks
_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_hits: dict[str, deque] = defaultdict(deque)

UNSUPPORTED = "Sorry, I can only read text messages for now. Please type your question."


class WindowClosed(Exception):
    """24h customer-service window is closed and no template is configured."""


def conv_id_for(wa_id: str) -> str:
    return "whatsapp:" + hashlib.sha256(wa_id.encode()).hexdigest()[:16]


def verify_signature(raw: bytes, header: str, app_secret: str) -> bool:
    if not app_secret or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def extract_messages(payload: dict) -> list[dict]:
    """-> [{id, from, text|None}] from a webhook payload; status callbacks (delivered/read) are ignored."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []):
                kind = m.get("type")
                text = None
                if kind == "text":
                    text = m["text"]["body"]
                elif kind == "button":
                    text = m["button"]["text"]
                elif kind == "interactive":
                    i = m["interactive"]
                    text = (i.get("button_reply") or i.get("list_reply") or {}).get("title")
                out.append({"id": m["id"], "from": m["from"], "text": (text or "").strip() or None})
    return out


def _url(path: str) -> str:
    s = get_settings()
    return f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/{path}"


async def _post(payload: dict) -> None:
    s = get_settings()
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(_url("messages"), json={"messaging_product": "whatsapp", **payload},
                         headers={"Authorization": f"Bearer {s.whatsapp_access_token}"})
    if r.status_code >= 400:
        log.warning("whatsapp send failed %s: %s", r.status_code, r.text[:300])
        r.raise_for_status()


def _chunks(text: str) -> list[str]:
    parts = []
    while len(text) > MAX_LEN:
        cut = text.rfind("\n", 0, MAX_LEN)
        cut = cut if cut > 0 else MAX_LEN
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    return parts + [text]


async def window_open(conv_id: str) -> bool:
    async with SessionLocal() as db:
        last = await db.scalar(select(func.max(ChatMessage.created_at)).where(
            ChatMessage.conversation_id == conv_id, ChatMessage.sender == "customer"))
    return last is not None and datetime.now(timezone.utc) - last <= WINDOW


async def send_reply(conv_id: str, text: str) -> None:
    """Deliver `text` to the customer (AI replies and staff replies from the admin inbox)."""
    s = get_settings()
    async with SessionLocal() as db:
        contact = await db.get(ChannelContact, conv_id)
    if contact is None:
        raise RuntimeError(f"no WhatsApp contact for {conv_id}")
    if await window_open(conv_id):
        for part in _chunks(text):
            await _post({"to": contact.address, "type": "text", "text": {"body": part, "preview_url": False}})
    elif s.whatsapp_reengage_template:
        await _post({"to": contact.address, "type": "template", "template": {
            "name": s.whatsapp_reengage_template, "language": {"code": s.whatsapp_template_lang}}})
    else:
        raise WindowClosed("The 24-hour WhatsApp window is closed. Set WHATSAPP_REENGAGE_TEMPLATE to an approved template to re-open it.")


async def _mark_read(message_id: str) -> None:
    try:
        await _post({"status": "read", "message_id": message_id})
    except httpx.HTTPError:
        pass  # cosmetic


def _rate_limited(wa_id: str) -> bool:
    q, now = _hits[wa_id], time.time()
    while q and now - q[0] > 3600:
        q.popleft()
    q.append(now)
    return len(q) > MAX_PER_HOUR


async def _remember_contact(cid: str, wa_id: str) -> None:
    await cv.get_or_create(cid)
    async with SessionLocal() as db:
        await db.execute(insert(ChannelContact).values(conversation_id=cid, address=wa_id)
                         .on_conflict_do_update(index_elements=["conversation_id"], set_={"address": wa_id}))
        await db.commit()


async def handle_message(m: dict) -> None:
    if m["id"] in _seen:
        return
    _seen.append(m["id"])
    cid = conv_id_for(m["from"])
    async with _locks[cid]:
        await _mark_read(m["id"])
        if _rate_limited(m["from"]):
            log.warning("rate limit hit (%s)", cid)
            return
        await _remember_contact(cid, m["from"])
        if not m["text"]:
            await _post({"to": m["from"], "type": "text", "text": {"body": UNSUPPORTED}})
            return
        try:
            res = await handle_inbound(cid, m["text"][:2000], external_id=f"wa:{m['id']}")
            if res.reply:
                await send_reply(cid, res.reply)
                log.info("replied (%s)", cid)
        except Exception:  # noqa: BLE001
            log.exception("whatsapp handling failed (%s)", cid)


@router.get("/whatsapp/webhook")
async def verify(mode: str = Query(alias="hub.mode", default=""), token: str = Query(alias="hub.verify_token", default=""),
                 challenge: str = Query(alias="hub.challenge", default="")):
    expected = get_settings().whatsapp_verify_token
    if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
        return Response(challenge, media_type="text/plain")
    raise HTTPException(403, "Forbidden")


@router.post("/whatsapp/webhook")
async def webhook(request: Request):
    raw = await request.body()
    if not verify_signature(raw, request.headers.get("X-Hub-Signature-256", ""), get_settings().whatsapp_app_secret):
        raise HTTPException(403, "Bad signature")
    for m in extract_messages(await request.json()):
        asyncio.create_task(handle_message(m))  # ack within seconds or Meta retries
    return {"ok": True}
