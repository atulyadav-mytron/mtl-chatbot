"""Verified-email identity for the web widget.

A visitor proves they own an email address with a one-time code we send from the support mailbox. Their web chat is then
linked to that address, shown again on later visits (also from another device after re-verifying) and kept for
IDENTITY_RETENTION_DAYS (7). Expired messages are hidden at read time immediately and deleted by `purge_expired`.

Security notes: a typed email is never trusted; codes are 6 digits, HMAC-hashed, expire, allow 5 guesses and are rate
limited; responses never reveal whether an address is known. "Registered" is only enforced through the `is_registered`
hook below, because this service has no access to the website's user database.
"""
import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app import conversations as cv
from app.channels import email as email_channel
from app.config import get_settings
from app.db import ChatMessage, Conversation, Identity, IdentityCode, KnowledgeBase, SessionLocal
from app.handoff.states import HUMAN_OWNED, HandoffState
from app.observability import metrics

log = logging.getLogger("identity")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,}$")
MAX_ATTEMPTS = 5
MAX_CODES_PER_HOUR = 3


def enabled() -> bool:
    s = get_settings()
    return bool((s.identity_secret or s.admin_token) and s.imap_host and s.email_address and s.email_password and s.smtp_host)


def normalize_email(raw: str) -> str | None:
    e = (raw or "").strip().lower()
    return e if len(e) <= 254 and EMAIL_RE.match(e) and ".." not in e else None


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:1] + "***@" + domain) if name else "***@" + domain


async def is_registered(email: str) -> bool:
    """Hook: return False to refuse addresses that are not registered contributors. Default: any address that can
    prove ownership. Plug your platform's lookup here (e.g. an internal API call) when one exists."""
    return True


def _hash(code: str, email: str) -> str:
    s = get_settings()
    return hmac.new((s.identity_secret or s.admin_token).encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---- step 1: send a code ------------------------------------------------------------------------------------------------
async def start(email: str) -> bool:
    """Create and email a code. Always 'succeeds' from the caller's view (no account enumeration); returns whether mail was sent."""
    if not await is_registered(email):
        metrics.inc("identity_start_total", outcome="not_registered")
        return False
    async with SessionLocal() as s:
        recent = await s.scalar(select(func.count()).select_from(IdentityCode).where(IdentityCode.email == email, IdentityCode.created_at > _now() - timedelta(hours=1)))
        if (recent or 0) >= MAX_CODES_PER_HOUR:
            metrics.inc("identity_start_total", outcome="email_rate_limited")
            return False
        code = f"{secrets.randbelow(10**6):06d}"
        s.add(IdentityCode(email=email, code_hash=_hash(code, email), expires_at=_now() + timedelta(seconds=get_settings().identity_code_ttl)))
        await s.commit()
    mins = get_settings().identity_code_ttl // 60
    days = get_settings().identity_retention_days
    try:
        await email_channel.send_plain(email, "Your MyTron Labs chat code",
                                       f"Your verification code is {code}\n\nIt is valid for {mins} minutes. Enter it in the chat window to save this "
                                       f"conversation for {days} days and see it again later.\n\nIf you did not ask for this, ignore this email.")
    except Exception:  # noqa: BLE001
        log.exception("could not send verification email")
        metrics.inc("identity_start_total", outcome="send_failed")
        return False
    metrics.inc("identity_start_total", outcome="sent")
    return True


# ---- alternative to the code: the website's own login ---------------------------------------------------------------------
def site_login_enabled() -> bool:
    return bool(get_settings().contributor_api_url)


async def login_with_site_token(token: str, session_id: str | None) -> dict | None:
    """The visitor is logged in on the MyTron website. We never trust an email sent by the browser: the bearer token is
    forwarded to the configured contributor API (URL from settings only), which tells us whose token it is. The
    chat is then linked to that verified address exactly as after a code verification."""
    base = get_settings().contributor_api_url.rstrip("/")
    if not base or not token or len(token) > 4096:
        return None
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(f"{base}/v2/me", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        log.warning("contributor API unreachable")
        metrics.inc("identity_site_login_total", outcome="api_error")
        return None
    if r.status_code != 200:
        metrics.inc("identity_site_login_total", outcome="rejected")
        return None
    try:
        email = normalize_email(r.json().get("personal_email", ""))
    except ValueError:
        email = None
    if email is None:
        metrics.inc("identity_site_login_total", outcome="no_email")
        return None
    async with SessionLocal() as s:
        res = await s.execute(insert(Identity).values(email=email).on_conflict_do_update(index_elements=["email"], set_={"last_seen_at": _now()}).returning(Identity.id))
        identity_id = res.scalar_one()
        await s.commit()
    final_sid = await adopt(identity_id, session_id)
    metrics.inc("identity_site_login_total", outcome="ok")
    return {"session_id": final_sid, "email_masked": mask_email(email), "retention_days": get_settings().identity_retention_days}


# ---- step 2: verify the code, link / restore the conversation ---------------------------------------------------------------
async def verify(email: str, code: str, session_id: str | None) -> dict | None:
    code = (code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return None
    async with SessionLocal() as s:
        row = await s.scalar(select(IdentityCode).where(IdentityCode.email == email, IdentityCode.consumed.is_(False))
                             .order_by(IdentityCode.id.desc()).limit(1).with_for_update())
        if row is None or row.expires_at < _now() or row.attempts >= MAX_ATTEMPTS:
            await s.rollback()
            metrics.inc("identity_verify_total", outcome="no_valid_code")
            return None
        row.attempts += 1  # counted before comparing: parallel guesses cannot exceed the limit
        ok = hmac.compare_digest(row.code_hash, _hash(code, email))
        if ok:
            row.consumed = True
        await s.commit()
        if not ok:
            metrics.inc("identity_verify_total", outcome="wrong_code")
            return None
        res = await s.execute(insert(Identity).values(email=email).on_conflict_do_update(index_elements=["email"], set_={"last_seen_at": _now()}).returning(Identity.id))
        identity_id = res.scalar_one()
        await s.commit()
    final_sid = await adopt(identity_id, session_id)
    metrics.inc("identity_verify_total", outcome="ok")
    return {"session_id": final_sid, "email_masked": mask_email(email), "retention_days": get_settings().identity_retention_days}


async def adopt(identity_id: int, session_id: str | None) -> str:
    """Make `session_id`'s conversation the identity's conversation. If the identity already has one (e.g. from another
    device), the current anonymous chat is merged INTO it and its session id is returned, so the widget switches to it."""
    from app import service  # per-conversation turn locks (avoids merging under a running bot turn)

    async with SessionLocal() as s:
        primary_id = await s.scalar(select(Conversation.id).where(Conversation.identity_id == identity_id, Conversation.channel == "web")
                                    .order_by(Conversation.updated_at.desc()).limit(1))
    if session_id is None:
        if primary_id:
            return primary_id.split(":", 1)[1]
        session_id = uuid.uuid4().hex
    src_id = f"web:{session_id}"
    src_conv = await cv.get_or_create(src_id)
    if src_conv.identity_id not in (None, identity_id):
        # This browser's chat belongs to a DIFFERENT verified person (e.g. a shared computer). Never merge it into this
        # identity: switch to this identity's own conversation (or a fresh one) and leave the other person's chat untouched.
        metrics.inc("identity_foreign_session_total")
        if primary_id:
            return primary_id.split(":", 1)[1]
        fresh = uuid.uuid4().hex
        await cv.get_or_create(f"web:{fresh}")
        await cv.set_state(f"web:{fresh}", identity_id=identity_id)
        return fresh
    if primary_id is None or primary_id == src_id:
        await cv.set_state(src_id, identity_id=identity_id)
        return session_id
    first, second = sorted([src_id, primary_id])
    async with service._locks[first], service._locks[second]:
        async with SessionLocal() as s, s.begin():
            rows = {c.id: c for c in await s.scalars(select(Conversation).where(Conversation.id.in_([src_id, primary_id])).order_by(Conversation.id).with_for_update())}
            src, dst = rows[src_id], rows[primary_id]
            offset = dst.last_seq
            await s.execute(update(ChatMessage).where(ChatMessage.conversation_id == src_id).values(conversation_id=dst.id, seq=ChatMessage.seq + offset))
            dst.last_seq = offset + src.last_seq
            if HandoffState(src.handoff_state) in HUMAN_OWNED and HandoffState(dst.handoff_state) not in HUMAN_OWNED:
                for f in ("handoff_state", "mode", "needs_human", "status", "handoff_reason", "handoff_priority", "handoff_summary", "queued_at",
                          "unresolved_count", "human_request_count", "failure_count", "offer_pending"):
                    setattr(dst, f, getattr(src, f))  # an open handoff must survive the merge
            dst.updated_at = _now()
            await s.delete(src)
    metrics.inc("identity_merged_total")
    return primary_id.split(":", 1)[1]


async def touch(identity_id: int) -> None:
    async with SessionLocal() as s:
        await s.execute(update(Identity).where(Identity.id == identity_id).values(last_seen_at=_now()))
        await s.commit()


# ---- status / erasure ----------------------------------------------------------------------------------------------------------
async def status(session_id: str) -> dict:
    async with SessionLocal() as s:
        conv = await s.get(Conversation, f"web:{session_id}")
        ident = await s.get(Identity, conv.identity_id) if conv and conv.identity_id else None
    if ident is None:
        return {"verified": False, "retention_days": get_settings().identity_retention_days, "available": enabled()}
    return {"verified": True, "email_masked": mask_email(ident.email), "retention_days": get_settings().identity_retention_days, "available": True}


async def delete_my_data(session_id: str) -> dict | None:
    """User-initiated erasure: every conversation linked to this verified email, learned chunks, codes, and the identity."""
    async with SessionLocal() as s:
        conv = await s.get(Conversation, f"web:{session_id}")
        if conv is None or conv.identity_id is None:
            return None
        ident = await s.get(Identity, conv.identity_id)
        ids = list(await s.scalars(select(Conversation.id).where(Conversation.identity_id == conv.identity_id)))
    totals = {"conversations": 0, "messages": 0, "knowledge_chunks": 0}
    for cid in ids:
        r = await cv.erase_conversation(cid)
        totals["conversations"] += r["conversation"]; totals["messages"] += r["messages"]; totals["knowledge_chunks"] += r["knowledge_chunks"]
    async with SessionLocal() as s:
        if ident:
            await s.execute(delete(IdentityCode).where(IdentityCode.email == ident.email))
            await s.execute(delete(Identity).where(Identity.id == ident.id))
        await s.commit()
    return totals


# ---- retention: physical deletion --------------------------------------------------------------------------------------------------
async def purge_expired(now: datetime | None = None) -> dict:
    """Delete verified-email messages older than the retention window, plus anything that becomes empty/stale.
    Learned knowledge chunks derived from a chat that loses messages are removed too (strict: the 7-day promise wins)."""
    cutoff = (now or _now()) - timedelta(days=get_settings().identity_retention_days)
    out = {"messages": 0, "conversations": 0, "identities": 0, "knowledge_chunks": 0}
    ident_convs = select(Conversation.id).where(Conversation.identity_id.is_not(None))
    async with SessionLocal() as s:
        affected = (await s.execute(select(Conversation.id, Conversation.learned).where(
            Conversation.identity_id.is_not(None), Conversation.id.in_(select(ChatMessage.conversation_id).where(ChatMessage.created_at < cutoff))))).all()
        hashes = [hashlib.sha256(cid.encode()).hexdigest()[:12] for cid, learned in affected if learned]
        if hashes:
            out["knowledge_chunks"] = (await s.execute(delete(KnowledgeBase).where(KnowledgeBase.source == "human_handoff", KnowledgeBase.meta["conversation"].astext.in_(hashes)))).rowcount
            await s.execute(update(Conversation).where(Conversation.id.in_([cid for cid, learned in affected if learned])).values(learned=False))
        out["messages"] = (await s.execute(delete(ChatMessage).where(ChatMessage.conversation_id.in_(ident_convs), ChatMessage.created_at < cutoff))).rowcount
        out["conversations"] = (await s.execute(delete(Conversation).where(
            Conversation.identity_id.is_not(None), Conversation.updated_at < cutoff,
            ~exists().where(ChatMessage.conversation_id == Conversation.id)))).rowcount
        out["identities"] = (await s.execute(delete(Identity).where(
            Identity.last_seen_at < cutoff, ~exists().where(Conversation.identity_id == Identity.id)))).rowcount
        await s.execute(delete(IdentityCode).where(IdentityCode.created_at < (now or _now()) - timedelta(days=1)))
        await s.commit()
    if any(out.values()):
        metrics.inc("identity_purged_messages_total", out["messages"])
        log.info("retention purge: %s", out)
    return out
