"""Parse WhatsApp-Business style .txt exports into anonymised, embeddable chunks.

Line format:  [HH:MM, DD/MM/YYYY] Sender: text   (continuation lines have no prefix)
Anything before the first timestamped line (ad banner, "View details", ...) is kept
as optional ad-context metadata, not as a message.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

LINE_RE = re.compile(r"^‎?\[(\d{1,2}:\d{2}), (\d{1,2}/\d{1,2}/\d{4})\] (.+?): (.*)$")
PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{8,}\d")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
ID_RE = re.compile(r"\bMTL-?\d{3,}\b", re.I)  # contributor ids
SYSTEM_NOISE = ("<media omitted>", "image omitted", "this message was deleted", "messages and calls are end-to-end encrypted")


@dataclass
class Message:
    ts: datetime
    sender: str
    text: str
    is_staff: bool


@dataclass
class Conversation:
    messages: list[Message] = field(default_factory=list)
    header: list[str] = field(default_factory=list)


def mask_pii(text: str) -> str:
    return ID_RE.sub("[contributor-id]", EMAIL_RE.sub("[email]", PHONE_RE.sub("[phone]", text)))


def parse_messages(raw: str, staff_names: set[str]) -> tuple[list[str], list[Message]]:
    header: list[str] = []
    msgs: list[Message] = []
    for line in raw.splitlines():
        m = LINE_RE.match(line)
        if m:
            hhmm, date, sender, text = m.groups()
            ts = datetime.strptime(f"{date} {hhmm}", "%d/%m/%Y %H:%M")  # DD/MM/YYYY
            msgs.append(Message(ts, sender.strip(), text, sender.strip().lower() in staff_names))
        elif msgs:
            msgs[-1].text += "\n" + line
        elif line.strip():
            header.append(line.strip())
    msgs = [x for x in msgs if not any(n in x.text.lower() for n in SYSTEM_NOISE)]
    for x in msgs:
        x.text = mask_pii(x.text).strip()
    return header, [x for x in msgs if x.text]


def split_conversations(msgs: list[Message], gap: timedelta = timedelta(hours=24)) -> list[list[Message]]:
    out: list[list[Message]] = []
    for m in msgs:
        if out and m.ts - out[-1][-1].ts <= gap:
            out[-1].append(m)
        else:
            out.append([m])
    return out


def _merge_turns(msgs: list[Message]) -> list[tuple[str, str]]:
    """Collapse consecutive messages from the same side into one turn."""
    turns: list[tuple[str, str]] = []
    for m in msgs:
        role = "Agent" if m.is_staff else "Customer"
        if turns and turns[-1][0] == role:
            turns[-1] = (role, turns[-1][1] + "\n" + m.text)
        else:
            turns.append((role, m.text))
    return turns


def chunk_conversation(msgs: list[Message], max_chars: int = 1500, overlap_turns: int = 1) -> list[str]:
    """Windows of whole turns up to max_chars, overlapping by `overlap_turns` for context."""
    turns = [f"{r}: {t}" for r, t in _merge_turns(msgs)]
    chunks: list[str] = []
    cur: list[str] = []
    for t in turns:
        if cur and sum(len(c) for c in cur) + len(t) > max_chars:
            chunks.append("\n".join(cur))
            cur = cur[-overlap_turns:] if overlap_turns else []
        cur.append(t)
    if cur and (not chunks or len(cur) > overlap_turns):
        chunks.append("\n".join(cur))
    return chunks


def parse_file(raw: str, staff_names: set[str], max_chars: int = 1500) -> list[dict]:
    """-> [{content, metadata}] ready for embedding."""
    header, msgs = parse_messages(raw, staff_names)
    results: list[dict] = []
    for convo in split_conversations(msgs):
        if not any(m.is_staff for m in convo):  # nothing to learn from unanswered chats
            continue
        for i, content in enumerate(chunk_conversation(convo, max_chars)):
            results.append(
                {
                    "content": content,
                    "metadata": {
                        "started_at": convo[0].ts.isoformat(),
                        "chunk_index": i,
                        "ad_context": " | ".join(header[:3]) if header else None,
                    },
                }
            )
    return results
