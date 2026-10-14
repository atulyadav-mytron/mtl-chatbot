"""Telegram channel via the Bot API (httpx only).

Modes (TELEGRAM_MODE):
  polling  - long-polls getUpdates; needs no public URL (local dev / simple deploys)
  webhook  - Telegram POSTs to /telegram/webhook; needs HTTPS + PUBLIC_BASE_URL (production)
Conversation id is "telegram:<chat_id>".
"""
import asyncio
import hmac
import logging
from collections import defaultdict

import httpx
from fastapi import APIRouter, Header, HTTPException, Request

from app.config import get_settings
from app.service import handle_inbound

log = logging.getLogger("telegram")
router = APIRouter()
MAX_LEN = 4096
_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)  # serialise turns per chat
_seen: list[int] = []  # recent update_ids, de-dupes webhook retries

WELCOME = "Hi! Welcome to MyTron Labs. Ask me anything about earning by recording everyday moments, or type \"human\" to talk to our team."


HELP = (
    "I can help with:\n"
    "• How earning with MyTron Labs works\n"
    "• Who can join and device requirements\n"
    "• Getting started: the Atlas Capture app, organisation code and recording emails\n"
    "• Payouts: methods, rates and the $10 minimum\n\n"
    "Just type your question. To talk to a person, send /human."
)


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{get_settings().telegram_bot_token}/{method}"


async def tg_call(client: httpx.AsyncClient, method: str, **payload) -> dict:
    r = await client.post(_api(method), json=payload, timeout=40)
    data = r.json()
    if not data.get("ok"):
        log.warning("telegram %s failed: %s", method, data.get("description"))
    return data


def _split(text: str) -> list[str]:
    parts = []
    while len(text) > MAX_LEN:
        cut = text.rfind("\n", 0, MAX_LEN)
        if cut <= 0:
            cut = MAX_LEN
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    return parts + [text]


async def send_text(chat_id: int | str, text: str) -> None:
    """Also used by the admin inbox to deliver human replies."""
    async with httpx.AsyncClient() as c:
        for part in _split(text):
            await tg_call(c, "sendMessage", chat_id=chat_id, text=part)  # plain text: no markdown injection


async def handle_update(update: dict) -> None:
    uid = update.get("update_id")
    if uid in _seen:
        return
    _seen.append(uid)
    del _seen[:-500]

    msg = update.get("message")
    if not msg or msg.get("chat", {}).get("type") != "private":
        return  # ignore groups/channels/edits
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    async with _locks[chat_id]:
        if text.startswith("/start"):
            await send_text(chat_id, WELCOME)
            return
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if cmd == "/help":
            await send_text(chat_id, HELP)
            return
        if cmd == "/human":
            text = "I want to talk to a human"  # goes through the normal handoff flow
        if not text:
            await send_text(chat_id, "Sorry, I can only read text messages for now. Please type your question.")
            return
        async with httpx.AsyncClient() as c:
            await tg_call(c, "sendChatAction", chat_id=chat_id, action="typing")
        try:
            res = await handle_inbound(f"telegram:{chat_id}", text[:2000], external_id=f"tg:{uid}")
        except Exception:  # noqa: BLE001
            log.exception("agent failed")
            await send_text(chat_id, "Sorry, I'm having trouble right now. Please try again in a moment.")
            return
        if res.reply:
            await send_text(chat_id, res.reply)


async def poll_forever() -> None:
    offset = 0
    async with httpx.AsyncClient() as c:
        await tg_call(c, "deleteWebhook")  # polling and webhook are mutually exclusive
        while True:
            try:
                data = await tg_call(c, "getUpdates", offset=offset, timeout=30, allowed_updates=["message"])
                for u in data.get("result", []):
                    offset = u["update_id"] + 1
                    asyncio.create_task(handle_update(u))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("polling error")
                await asyncio.sleep(5)


async def register_webhook() -> None:
    s = get_settings()
    async with httpx.AsyncClient() as c:
        await tg_call(c, "setWebhook", url=f"{s.public_base_url.rstrip('/')}/telegram/webhook",
                      secret_token=s.telegram_webhook_secret, allowed_updates=["message"])


@router.post("/telegram/webhook")
async def webhook(request: Request, x_telegram_bot_api_secret_token: str = Header(default="")):
    secret = get_settings().telegram_webhook_secret
    if not secret or not hmac.compare_digest(x_telegram_bot_api_secret_token, secret):
        raise HTTPException(403, "Forbidden")
    asyncio.create_task(handle_update(await request.json()))  # ack fast; Telegram retries on slow replies
    return {"ok": True}
