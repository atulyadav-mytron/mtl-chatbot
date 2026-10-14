import logging
import re

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import identity
from app.observability import metrics
from app.ratelimit import RateLimiter

log = logging.getLogger("identity")
router = APIRouter(prefix="/api/identity")
SID = r"^[A-Za-z0-9_-]{1,64}$"
_start_limiter = RateLimiter(10, 3600)   # code requests per IP per hour
_verify_limiter = RateLimiter(30, 600)   # verification attempts per IP per 10 min


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


class StartIn(BaseModel):
    email: str = Field(max_length=254)


class VerifyIn(BaseModel):
    email: str = Field(max_length=254)
    code: str = Field(max_length=12)
    session_id: str | None = Field(default=None, pattern=SID)


class SessionIn(BaseModel):
    session_id: str = Field(pattern=SID)


def _require_enabled() -> None:
    if not identity.enabled():
        raise HTTPException(503, "Saving chat history is not available right now.")


@router.post("/start")
async def start(body: StartIn, request: Request) -> dict:
    _require_enabled()
    email = identity.normalize_email(body.email)
    if email is None:
        raise HTTPException(422, "Please enter a valid email address.")
    if not _start_limiter.hit(_ip(request)):
        metrics.inc("rate_limited_total", scope="identity_start")
        raise HTTPException(429, "Too many requests. Please try again later.")
    await identity.start(email)
    # Identical answer whether or not a mail was sent or the address is known: no account enumeration.
    return {"sent": True, "message": "If this address can be verified, a code is on its way."}


@router.post("/verify")
async def verify(body: VerifyIn, request: Request) -> dict:
    _require_enabled()
    if not _verify_limiter.hit(_ip(request)):
        metrics.inc("rate_limited_total", scope="identity_verify")
        raise HTTPException(429, "Too many attempts. Please try again later.")
    email = identity.normalize_email(body.email)
    res = await identity.verify(email, body.code, body.session_id) if email else None
    if res is None:
        raise HTTPException(400, "That code is invalid or has expired.")
    return res


class SiteLoginIn(BaseModel):
    session_id: str | None = Field(default=None, pattern=SID)


@router.post("/site-login")
async def site_login(body: SiteLoginIn, request: Request, authorization: str | None = Header(default=None)) -> dict:
    """Link this chat to the contributor who is logged in on the website (token verified against the contributor API)."""
    if not identity.site_login_enabled():
        raise HTTPException(503, "Saving chat history is not available right now.")
    if not _verify_limiter.hit(_ip(request)):
        metrics.inc("rate_limited_total", scope="identity_site_login")
        raise HTTPException(429, "Too many requests. Please try again later.")
    token = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    res = await identity.login_with_site_token(token, body.session_id)
    if res is None:
        raise HTTPException(401, "Not signed in.")
    return res


@router.get("/status")
async def status(request: Request, session_id: str = Query(pattern=SID)) -> dict:
    if not _verify_limiter.hit(_ip(request)):
        raise HTTPException(429, "Too many requests.")
    return await identity.status(session_id)


@router.post("/delete")
async def delete_history(body: SessionIn, request: Request) -> dict:
    """Erase the verified user's chat history now (all conversations linked to their email)."""
    if not _verify_limiter.hit(_ip(request)):
        raise HTTPException(429, "Too many requests.")
    res = await identity.delete_my_data(body.session_id)
    if res is None:
        raise HTTPException(404, "Nothing to delete.")
    return res
