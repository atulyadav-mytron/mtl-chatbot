"""Prompt-injection hygiene and output filtering.

Defences are layered and none is a guarantee: (1) untrusted text is delimited and its tag characters are
neutralised, (2) the system prompt says it is data, (3) the model has NO tools that can act on accounts,
(4) replies are scanned for secrets, prompt leakage and stray personal data before leaving the server.
"""
import re

from app.config import get_settings
from app.ingestion.whatsapp_parser import EMAIL_RE, PHONE_RE

SYSTEM_MARKERS = ("support assistant for MyTron Labs", "<context>", "</context>", "Return ONLY a JSON object")
_SECRET_PATTERNS = [
    re.compile(r"\bnvapi-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"),  # Telegram bot token
    re.compile(r"\bEAA[A-Za-z0-9]{40,}\b"),  # Meta access token
]
SAFE_FALLBACK = "Sorry, I can't help with that. Is there something about MyTron Labs I can help you with?"
MAX_REPLY = 3500


def neutralize(text: str) -> str:
    """Make untrusted text unable to close/open our prompt delimiters or fake control tokens."""
    return (text.replace("<", "‹").replace(">", "›").replace("[[", "[ [").replace("]]", "] ]"))


def _configured_secrets() -> list[str]:
    s = get_settings()
    vals = [s.llm_api_key, s.embedding_api_key, s.telegram_bot_token, s.email_password, s.whatsapp_access_token,
            s.whatsapp_app_secret, s.admin_token, s.telegram_webhook_secret, s.whatsapp_verify_token]
    return [v for v in vals if v and len(v) >= 8]


def sanitize_reply(text: str) -> tuple[str, list[str]]:
    """-> (safe_text, flags). Flags are for metrics/logs; the text is always safe to send."""
    flags: list[str] = []
    out = text
    for secret in _configured_secrets():
        if secret in out:
            out = out.replace(secret, "[redacted]")
            flags.append("secret_value")
    for pat in _SECRET_PATTERNS:
        if pat.search(out):
            out = pat.sub("[redacted]", out)
            flags.append("secret_pattern")
    if any(m.lower() in out.lower() for m in SYSTEM_MARKERS):
        flags.append("prompt_leak")
        return SAFE_FALLBACK, flags
    out = out.replace("[[HANDOFF]]", "")
    # personal data: the bot must never surface phone numbers/emails, except our own company addresses
    masked = PHONE_RE.sub("[phone]", out)
    def _email(m):
        addr = m.group(0).rstrip(".,;:!?)")  # EMAIL_RE also swallows sentence punctuation
        return m.group(0) if addr.lower().endswith("@mytronlabs.com") else "[email]" + m.group(0)[len(addr):]

    masked = EMAIL_RE.sub(_email, masked)
    if masked != out:
        flags.append("pii_masked")
    return masked.strip()[:MAX_REPLY], flags
