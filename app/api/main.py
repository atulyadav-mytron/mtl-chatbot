import asyncio
import logging
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select, text

from app import conversations as cv
from app import identity
from app.api.identity_routes import router as identity_router
from app.api.admin import require_admin, router as admin_router
from app.channels import email as email_channel
from app.channels import telegram, whatsapp
from app.config import get_settings
from app.db import ChatMessage, Conversation, SessionLocal, init_db
from app.handoff.states import HUMAN_OWNED, HandoffState
from app.observability import metrics, setup_logging
from app.ratelimit import RateLimiter
from app.service import handle_inbound

setup_logging()
log = logging.getLogger("api")
settings = get_settings()
_ip_limiter = RateLimiter(settings.web_ip_rate_max, 60)
_history_limiter = RateLimiter(240, 60)  # history/polling reads per IP per minute (widget polls every 3 s = 20/min)
SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


async def _retention_loop() -> None:
    while True:
        try:
            n = await cv.purge_old(settings.retention_days)
            if n:
                log.info("retention: erased %d finished conversation(s)", n)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("retention job failed")
        await asyncio.sleep(86400)


async def _identity_purge_loop() -> None:
    while True:  # first sweep runs immediately at startup, then periodically; reads already hide expired data in between
        try:
            await identity.purge_expired()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("identity purge failed")
        await asyncio.sleep(settings.identity_purge_interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    tasks: list[asyncio.Task] = []
    if settings.imap_host and settings.email_address and settings.email_password:
        tasks.append(asyncio.create_task(email_channel.poll_forever()))
    if settings.telegram_bot_token:
        if settings.telegram_mode == "webhook":
            await telegram.register_webhook()
        else:
            tasks.append(asyncio.create_task(telegram.poll_forever()))
    if settings.retention_days > 0:
        tasks.append(asyncio.create_task(_retention_loop()))
    tasks.append(asyncio.create_task(_identity_purge_loop()))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()


app = FastAPI(title="Mytron Labs Agent", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware, allow_origins=settings.cors_origin_list, allow_methods=["POST", "GET"], allow_headers=["*"]
)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    client_msg_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")  # optional retry key


class ChatOut(BaseModel):
    reply: str | None  # None while a human has the conversation
    reply_id: int | None
    mode: str
    session_id: str
    user_message_id: int | None = None  # additive: the customer's message as persisted
    messages: list[dict] = []  # additive: the persisted messages this turn created (same shape as the history endpoint)


@app.post("/api/chat", response_model=ChatOut)
async def chat(body: ChatIn, request: Request) -> ChatOut:
    ip = request.client.host if request.client else "unknown"  # behind a proxy, configure it to pass the real client IP
    if not _ip_limiter.hit(ip):
        metrics.inc("rate_limited_total", scope="ip")
        raise HTTPException(429, "Too many requests. Please slow down.")
    sid = body.session_id or uuid.uuid4().hex
    try:
        res = await handle_inbound(f"web:{sid}", body.message, external_id=f"web:{body.client_msg_id}" if body.client_msg_id else None)
    except Exception as e:  # noqa: BLE001
        log.exception("web chat failed")
        raise HTTPException(502, "The assistant is temporarily unavailable.") from e
    rows = await cv.get_public_by_ids(f"web:{sid}", [i for i in (res.user_message_id, res.reply_id) if i])
    return ChatOut(reply=res.reply, reply_id=res.reply_id, mode=res.mode, session_id=sid, user_message_id=res.user_message_id,
                   messages=[cv.serialize_message(m, sid) for m in rows])


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.get("/api/chat/{session_id}/messages")
async def history(session_id: str, request: Request, after_seq: int | None = Query(None, ge=0), before_seq: int | None = Query(None, ge=1),
                  limit: int = Query(50, ge=1, le=200)) -> dict:
    """THE conversation history for the chat bubble: user, assistant, human-agent and system messages, ascending by `seq`.
    No cursor = latest page; `before_seq` = older page; `after_seq` = everything newer (used for polling / reconnect recovery).
    Access is scoped by the unguessable session id; only `public` messages are ever returned."""
    if not SID_RE.match(session_id):
        raise HTTPException(404, "Not found")
    if after_seq is not None and before_seq is not None:
        raise HTTPException(400, "Use either after_seq or before_seq")
    if not _history_limiter.hit(_client_ip(request)):
        metrics.inc("rate_limited_total", scope="history")
        raise HTTPException(429, "Too many requests. Please slow down.")
    cid = f"web:{session_id}"
    async with SessionLocal() as s:
        conv = await s.get(Conversation, cid)
    page = await cv.fetch_public_messages(cid, after_seq=after_seq, before_seq=before_seq, limit=limit, since=cv.identity_cutoff(conv))
    mode = "human" if conv and HandoffState(conv.handoff_state) in HUMAN_OWNED else "ai"
    return {"conversation_id": session_id, "mode": mode, "messages": [cv.serialize_message(m, session_id) for m in page["rows"]],
            "has_more_before": page["has_more_before"], "has_more_after": page["has_more_after"]}


@app.get("/api/chat/{session_id}/updates", deprecated=True)
async def updates(session_id: str, request: Request, after: int = 0):
    """Legacy (human replies only, cursor = message id). Kept so cached older widgets keep working; the widget uses /messages."""
    if not SID_RE.match(session_id) or not _history_limiter.hit(_client_ip(request)):
        raise HTTPException(404, "Not found")
    cid = f"web:{session_id}"
    async with SessionLocal() as s:
        conv = await s.get(Conversation, cid)
        if conv is None:
            return {"mode": "ai", "messages": []}
        rows = await s.scalars(select(ChatMessage).where(ChatMessage.conversation_id == cid, ChatMessage.id > after, ChatMessage.sender == "human",
                                                         ChatMessage.visibility == "public").order_by(ChatMessage.seq))
        mode = "human" if HandoffState(conv.handoff_state) in HUMAN_OWNED else "ai"
        return {"mode": mode, "messages": [{"id": m.id, "text": m.content, "staff_name": m.staff_name} for m in rows]}


app.include_router(admin_router)
app.include_router(identity_router)
app.include_router(telegram.router)
app.include_router(whatsapp.router)


@app.get("/health")
async def health() -> dict:
    return {"ok": True}  # liveness only


@app.get("/health/ready")
async def ready(response: Response) -> dict:
    """Readiness: can we reach the database? Also reports which channels are configured."""
    try:
        async with SessionLocal() as s:
            await s.execute(text("SELECT 1"))
        db_ok = True
    except Exception:  # noqa: BLE001
        db_ok = False
        response.status_code = 503
    return {"ok": db_ok, "db": db_ok, "channels": {
        "telegram": bool(settings.telegram_bot_token), "email": bool(settings.imap_host and settings.email_password),
        "whatsapp": bool(settings.whatsapp_access_token), "web": True, "verified_history": identity.enabled()}}


@app.get("/metrics", dependencies=[Depends(require_admin)])
async def metrics_endpoint() -> Response:
    return Response(metrics.render(), media_type="text/plain")


app.mount("/widget", StaticFiles(directory=Path(__file__).parents[2] / "widget", html=True), name="widget")
