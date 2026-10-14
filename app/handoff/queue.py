"""Interface to whatever staff-side system receives escalations.

Only one real implementation exists: InboxQueue = the built-in admin inbox (conversations in HUMAN_QUEUED)
plus an optional Slack-compatible webhook. There is NO integration with an external helpdesk, ticketing,
callback or phone system. To add one, implement `HumanSupportQueue.enqueue` and call `set_queue()`
(see docs/HUMAN_HANDOFF_POLICY.md). The bot only claims success when `enqueue` reports ok.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import SessionLocal, StaffPresence

log = logging.getLogger("handoff")


@dataclass
class EnqueueResult:
    ok: bool  # the request is durably accepted by the support system
    staff_online: bool = False
    notified: bool = False  # a push notification was delivered (webhook), separate from being queued
    detail: str = ""


class HumanSupportQueue(Protocol):
    async def enqueue(self, conv_ref: str, channel: str, priority: str, reason: str) -> EnqueueResult: ...


async def touch_presence(name: str = "inbox") -> None:
    async with SessionLocal() as db:
        stmt = insert(StaffPresence).values(name=name)
        await db.execute(stmt.on_conflict_do_update(index_elements=["name"], set_={"last_seen": datetime.now(timezone.utc)}))
        await db.commit()


async def staff_online(name: str = "inbox") -> bool:
    async with SessionLocal() as db:
        row = await db.get(StaffPresence, name)
    if row is None:
        return False
    return datetime.now(timezone.utc) - row.last_seen <= timedelta(seconds=get_settings().staff_online_seconds)


async def _webhook(channel: str, priority: str, reason: str, conv_ref: str) -> bool:
    url = get_settings().handoff_webhook_url
    if not url:
        return False
    try:  # no customer text is sent to the webhook, only routing metadata
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.post(url, json={"text": f"[{priority}] Human requested ({reason}) on {channel} chat {conv_ref}. Open the admin inbox."})
        return r.status_code < 300
    except httpx.HTTPError:
        log.warning("handoff webhook failed")
        return False


class InboxQueue:
    async def enqueue(self, conv_ref: str, channel: str, priority: str, reason: str) -> EnqueueResult:
        online = await staff_online()
        notified = await _webhook(channel, priority, reason, conv_ref)
        return EnqueueResult(ok=True, staff_online=online, notified=notified)


_queue: HumanSupportQueue = InboxQueue()


def get_queue() -> HumanSupportQueue:
    return _queue


def set_queue(q: HumanSupportQueue) -> None:
    global _queue
    _queue = q
