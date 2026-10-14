"""Email channel: IMAP polling in, SMTP out (stdlib only).

One sender address = one conversation ("email:<hash>"), so the agent keeps memory across replies.
Automated mail (no-reply, newsletters, bounces, out-of-office) is ignored to prevent reply loops.
"""
import asyncio
import hashlib
import imaplib
import logging
import re
import smtplib
import time
from collections import defaultdict, deque
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.utils import formataddr, make_msgid, parseaddr

from bs4 import BeautifulSoup
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import ChannelContact, SessionLocal
from app.service import handle_inbound

log = logging.getLogger("email")
MAX_BODY = 2000
_sent: dict[str, deque] = defaultdict(deque)  # per-sender reply timestamps

NOREPLY_RE = re.compile(r"(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounce|notifications?@)", re.I)
QUOTE_START = re.compile(
    r"^(On .{5,200}wrote:|-{2,}\s*(Original Message|Forwarded message)\s*-{2,}|From:\s.+|De:\s.+|_{5,}|Sent from my .+)\s*$", re.I
)
SIGNATURE = "Best regards,\nMyTron Labs Support\nhttps://www.mytronlabs.com"


def conv_id_for(address: str) -> str:
    return "email:" + hashlib.sha256(address.lower().encode()).hexdigest()[:16]


def is_automated(msg: Message, sender: str, own: str) -> bool:
    if not sender or sender.lower() == own.lower() or NOREPLY_RE.search(sender):
        return True
    if msg.get("Auto-Submitted", "no").lower() != "no":
        return True
    if msg.get("Precedence", "").lower() in ("bulk", "junk", "list", "auto_reply"):
        return True
    if msg.get("List-Id") or msg.get("List-Unsubscribe") or msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    return bool(re.match(r"(auto(matic)? ?reply|out of office|undeliverable|delivery status)", msg.get("Subject", ""), re.I))


def _body_text(msg: Message) -> str:
    plain = html = None
    for part in msg.walk():
        if part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype in ("text/plain", "text/html"):
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if ctype == "text/plain" and plain is None:
                plain = text
            elif ctype == "text/html" and html is None:
                html = text
    if plain is not None:
        return plain
    return BeautifulSoup(html, "lxml").get_text("\n", strip=True) if html else ""


def clean_body(text: str) -> str:
    """Keep only the new part of a reply: drop quoted history and the signature."""
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if QUOTE_START.match(line.strip()) or line.strip() == "--" or line.startswith(">"):
            if line.startswith(">"):
                continue
            break
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()[:MAX_BODY]


def _rate_limited(sender: str) -> bool:
    q, now = _sent[sender], time.time()
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= get_settings().email_max_per_hour:
        return True
    q.append(now)
    return False


def _safe_header(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value).strip()[:300]


def _send_smtp(msg: EmailMessage) -> None:
    s = get_settings()
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(s.email_address, s.email_password)
        smtp.send_message(msg)


async def send_reply(conv_id: str, text: str) -> None:
    """Send `text` to the conversation's sender, threaded onto their last message. Also used by the admin inbox."""
    s = get_settings()
    async with SessionLocal() as db:
        c = await db.get(ChannelContact, conv_id)
    if c is None:
        raise RuntimeError(f"no email contact for {conv_id}")
    m = EmailMessage()
    m["From"] = formataddr((s.email_from_name, s.email_address))
    m["To"] = c.address
    m["Subject"] = c.subject if c.subject.lower().startswith("re:") else f"Re: {c.subject or 'your message'}"
    m["Message-ID"] = make_msgid(domain=s.email_address.split("@")[-1])
    if c.last_message_id:
        m["In-Reply-To"] = m["References"] = c.last_message_id
    m["Auto-Submitted"] = "auto-replied"  # stops other auto-responders from answering us
    m.set_content(f"{text}\n\n{SIGNATURE}")
    await asyncio.to_thread(_send_smtp, m)


async def send_plain(to: str, subject: str, body: str) -> None:
    """One-off transactional mail from the support mailbox (used for verification codes)."""
    s = get_settings()
    m = EmailMessage()
    m["From"] = formataddr((s.email_from_name, s.email_address))
    m["To"] = to
    m["Subject"] = _safe_header(subject)
    m["Message-ID"] = make_msgid(domain=s.email_address.split("@")[-1])
    m["Auto-Submitted"] = "auto-generated"
    m.set_content(body)
    await asyncio.to_thread(_send_smtp, m)


async def _remember_contact(conv_id: str, address: str, subject: str, message_id: str) -> None:
    from app import conversations as cv

    await cv.get_or_create(conv_id)
    async with SessionLocal() as db:
        stmt = insert(ChannelContact).values(conversation_id=conv_id, address=address, subject=subject, last_message_id=message_id)
        await db.execute(stmt.on_conflict_do_update(index_elements=["conversation_id"], set_={"subject": subject, "last_message_id": message_id}))
        await db.commit()


async def process_message(raw: bytes) -> None:
    s = get_settings()
    msg = message_from_bytes(raw)
    sender = parseaddr(msg.get("From", ""))[1].lower()
    cid = conv_id_for(sender) if sender else "email:unknown"
    if is_automated(msg, sender, s.email_address):
        log.info("skipped automated mail (%s)", cid)
        return
    body = clean_body(_body_text(msg))
    if not body:
        log.info("skipped mail with empty body (%s)", cid)
        return
    if _rate_limited(sender):
        log.warning("rate limit hit, not replying (%s)", cid)
        return
    log.info("processing mail (%s, %d chars)", cid, len(body))
    await _remember_contact(cid, sender, _safe_header(msg.get("Subject", "")), _safe_header(msg.get("Message-ID", "")))
    ext = _safe_header(msg.get("Message-ID", "")) or None
    res = await handle_inbound(cid, body, external_id=f"em:{ext}" if ext else None)
    if res.reply:
        await send_reply(cid, res.reply)
        log.info("replied (%s)", cid)
    else:
        log.info("human mode, no AI reply (%s)", cid)


def _fetch_unseen() -> list[tuple[bytes, bytes]]:
    """Fetch unread mail WITHOUT marking it read; messages are marked read only after they were processed,
    so a crash mid-way means a retry (safe: handle_inbound de-duplicates on Message-ID)."""
    s = get_settings()
    with imaplib.IMAP4_SSL(s.imap_host, s.imap_port) as imap:
        imap.login(s.email_address, s.email_password)
        imap.select("INBOX")
        _, data = imap.uid("SEARCH", None, "UNSEEN")
        out = []
        for num in data[0].split():
            _, parts = imap.uid("FETCH", num, "(BODY.PEEK[])")
            out.append((num, parts[0][1]))
        return out


def _mark_seen(nums: list[bytes]) -> None:
    if not nums:
        return
    s = get_settings()
    with imaplib.IMAP4_SSL(s.imap_host, s.imap_port) as imap:
        imap.login(s.email_address, s.email_password)
        imap.select("INBOX")
        for num in nums:
            imap.uid("STORE", num, "+FLAGS", "\\Seen")


MAX_ATTEMPTS = 3  # a message that keeps failing is given up on, so one poison mail cannot block the inbox
_attempts: dict[bytes, int] = defaultdict(int)


async def poll_forever() -> None:
    interval = get_settings().email_poll_seconds
    log.info("email poller started for %s every %ds", get_settings().email_address, interval)
    while True:
        try:
            batch = await asyncio.to_thread(_fetch_unseen)
            if batch:
                log.info("fetched %d unread mail(s)", len(batch))
            done: list[bytes] = []
            for num, raw in batch:
                try:
                    await process_message(raw)
                    done.append(num)
                except Exception:  # noqa: BLE001
                    _attempts[num] += 1
                    log.exception("failed to process email (attempt %d/%d)", _attempts[num], MAX_ATTEMPTS)
                    if _attempts[num] >= MAX_ATTEMPTS:
                        done.append(num)
            await asyncio.to_thread(_mark_seen, done)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("imap poll error")
        await asyncio.sleep(interval)
