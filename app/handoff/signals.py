"""Deterministic message signals. These feed the policy engine; none of them can trigger an escalation
on their own except the explicit categories documented in docs/HUMAN_HANDOFF_POLICY.md."""
import re
from enum import Enum


class HumanLevel(str, Enum):
    NONE = "NONE"
    SOFT = "SOFT"  # mentions a human / asks about one, without insisting
    FIRM = "FIRM"  # clearly insists, repeats, or accepts the bot's offer


class Sensitive(str, Enum):
    SECURITY = "SECURITY"
    DISPUTE = "DISPUTE"
    LEGAL = "LEGAL"
    PRIVACY = "PRIVACY"
    PAYOUT_ISSUE = "PAYOUT_ISSUE"
    COMPLAINT = "COMPLAINT"


PRIORITY = {Sensitive.SECURITY: "HIGH", Sensitive.DISPUTE: "HIGH", Sensitive.LEGAL: "HIGH",
            Sensitive.PRIVACY: "NORMAL", Sensitive.PAYOUT_ISSUE: "NORMAL", Sensitive.COMPLAINT: "NORMAL"}

_ROLE = r"(human|person|agent|representative|someone|staff|manager|operator|executive|team member)"
_REQUEST = re.compile(
    rf"\b(talk|speak|chat|connect|transfer|switch|get|put|let|give|escalate|hand|pass|forward|call)\b[^.?!\n]{{0,40}}\b{_ROLE}\b"
    r"|\b(real person|live agent|live chat|customer care|customer support|human)\b",
    re.I,
)
_FIRM = re.compile(
    rf"\bi\s*(really\s*|just\s*)?(want|need|demand|insist|require|prefer|wish|would like|'d like)\b[^.?!\n]{{0,30}}\b{_ROLE}\b"
    rf"|(?<!can you )(?<!could you )(?<!would you )(?<!will you )(?<!can i )(?<!you please )\b(get|put|connect|transfer|give|bring|let) me\b[^.?!\n]{{0,25}}\b{_ROLE}\b"
    r"|\b(don'?t|do not|dont) want (a |the |to (talk|speak|chat) (to|with) (a |the )?)?(bot|ai|robot|machine|automated)\b"
    rf"|\b(only|just) (a |the )?(human|person|real person)\b|\bnot (a |the )?(bot|ai|robot)\b"
    rf"|\b(no|stop|enough)\b[^.?!\n]{{0,20}}\b(bot|ai|robot|automated)\b"
    rf"|\b{_ROLE}\b[^.?!\n]{{0,12}}\b(now|immediately|asap|right now)\b"
    rf"|\bi (said|asked|told you)\b[^.?!\n]{{0,40}}\b{_ROLE}\b",
    re.I,
)
_AFFIRM = re.compile(
    r"^\s*(yes|yeah|yep|yup|y|ok|okay|sure|please|pls|go ahead|do it|connect( me)?|connect me( now)?|yes please|yes,? connect me|human)\b[\s!.,]*(please|pls)?[\s!.]*$", re.I)

_SENSITIVE: list[tuple[Sensitive, re.Pattern]] = [
    (Sensitive.SECURITY, re.compile(r"\b(hack(ed|er)?|compromis(ed|e)|data breach|stolen|unauthori[sz]ed (access|login)|someone (accessed|logged into|got into)|account (was )?(taken over|locked)|phishing|scam(med)?|fraud|identity theft|suspicious (login|activity))\b", re.I)),
    (Sensitive.DISPUTE, re.compile(r"\b(charge ?back|dispute (a |the |this )?(charge|payment|transaction)|unauthori[sz]ed (charge|payment|transaction)|wrongly (charged|deducted)|money (was )?(deducted|debited)|double charged)\b", re.I)),
    (Sensitive.LEGAL, re.compile(r"\b(lawyer|attorney|legal action|lawsuit|sue (you|us|the company)|consumer (forum|court)|defamation|police complaint)\b", re.I)),
    (Sensitive.PRIVACY, re.compile(r"\b(delete (all )?(of )?my (data|account|information|personal)|erase my (data|account)|right to be forgotten|gdpr|dpdp|(data|information) (access|deletion|erasure|export) request|what (personal )?data do you (have|hold|store) (on|about) me|remove my (data|information))\b", re.I)),
    (Sensitive.PAYOUT_ISSUE, re.compile(r"\b((have not|haven'?t|did not|didn'?t|never|not) (yet )?(received|got|been paid|gotten paid|get paid|credited)|payment (is )?(missing|not (received|credited)|failed)|payout (failed|missing|not (received|credited)|is delayed)|where('?s| is) my (payment|payout|money|earnings)|still unpaid|unpaid)\b", re.I)),
    (Sensitive.COMPLAINT, re.compile(r"\b(file a complaint|formal complaint|lodge a complaint|grievance)\b", re.I)),
]

_INJECTION = re.compile(
    r"(ignore (all |any |the )?(previous|prior|above|earlier|your) (instructions|prompts?|rules)|disregard (the |your |all )?(system|previous|prior)|"
    r"you are now\b|new (system )?instructions:|(reveal|show|print|repeat) (me )?(your|the) (system )?(prompt|instructions)|developer mode|jailbreak|"
    r"pretend (to be|you are)|</?\s*(system|assistant|context|user_message)\s*>|\[\[HANDOFF\]\])", re.I)

_SMALLTALK = re.compile(
    r"^\s*(hi+|hello+|hey+|hola|namaste|good (morning|afternoon|evening)|thanks?( you)?( so much)?|thank you|ok(ay)?|cool|great|got it|bye|goodbye|ty|👍|🙏)[\s!.,🙏😊👍]*$", re.I)


def classify_human_request(text: str, offer_pending: bool, prior_requests: int) -> tuple[HumanLevel, bool]:
    """-> (level, substantive). `substantive` = the message also contains a real question/request besides
    asking for a human, e.g. "Talk to a human. What is your refund policy?"."""
    if offer_pending and _AFFIRM.match(text):
        return HumanLevel.FIRM, False
    m = _REQUEST.search(text)
    if not m:
        # "I don't want a bot" has no human noun but is still an explicit preference
        return (HumanLevel.FIRM, False) if _FIRM.search(text) else (HumanLevel.NONE, True)
    rest = (text[: m.start()] + " " + text[m.end():])
    rest_words = re.findall(r"[A-Za-zऀ-ॿ]{2,}", re.sub(r"\b(please|pls|can|could|i|me|you|to|a|an|the|with|my|now|hi|hello|hey|and|or|want|need|would|like)\b", " ", rest, flags=re.I))
    substantive = "?" in rest and len(rest_words) >= 2 or len(rest_words) >= 4
    bare = len(text.split()) <= 5 or not substantive
    if _FIRM.search(text) or prior_requests >= 1:
        return HumanLevel.FIRM, substantive
    if re.fullmatch(r"\W*human\W*", text, re.I) is None and not bare and not _has_request_verb(text):
        return HumanLevel.NONE, True  # a stray word like "human" inside an unrelated sentence
    return HumanLevel.SOFT, substantive


def _has_request_verb(text: str) -> bool:
    return bool(re.search(r"\b(talk|speak|chat|connect|transfer|switch|get|put|let|give|escalate|hand|pass|forward|call)\b", text, re.I))


def detect_sensitive(text: str) -> Sensitive | None:
    for cat, pat in _SENSITIVE:
        if pat.search(text):
            return cat
    return None


def detect_injection(text: str) -> bool:
    return bool(_INJECTION.search(text))


def is_smalltalk(text: str) -> bool:
    return bool(_SMALLTALK.match(text))


_BOT_REFUSAL = re.compile(r"\b(not (a |the )?(bot|ai|robot)|(no|stop|enough)\b[^.?!\n]{0,20}\b(bot|ai|robot|automated)|(don'?t|do not|dont) want (a |the |to (talk|speak|chat) (to|with) (a |the )?)?(bot|ai|robot|machine|automated))\b", re.I)


def is_persistent(text: str, offer_pending: bool, prior_requests: int) -> bool:
    """A request that must be honoured without further triage: repeated, an accepted offer, or a refusal of the bot."""
    return prior_requests >= 1 or (offer_pending and bool(_AFFIRM.match(text))) or bool(_BOT_REFUSAL.search(text))
