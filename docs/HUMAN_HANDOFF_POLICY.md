# Human handoff policy

Implemented in `app/handoff/` (signals, policy, queue, states, store) and executed in `app/service.py`.
The same policy runs for web, Telegram, email and WhatsApp; only delivery differs per channel.

## Principle
Three separate steps: **(1) decide** (`policy.decide`, a pure function), **(2) execute** (`service._escalate`: state change + queue),
**(3) respond** (text reflects what actually happened). The model only *recommends* (`LLMOutput`); it cannot start or block a transfer.
Keywords alone never transfer a chat unless they match the explicit rules below.

## Decision table (evaluated in this order)
| # | Condition | Decision | reason_code | Notes |
|---|---|---|---|---|
| 1 | Sensitive category matched (security, dispute, legal, privacy, payout problem, formal complaint) | ESCALATE | `SENSITIVE_<CAT>` | Priority HIGH for security/dispute/legal, else NORMAL. Model not called. |
| 2a | **Persistent** firm request: asked before, said yes to the bot's offer, or refuses the bot ("I don't want a bot") | ESCALATE | `EXPLICIT_HUMAN_REQUEST` | Always honoured at once; no triage; the model cannot talk the user out of it. |
| 2b | **First** firm request ("I want/need…", "get me…") with `HANDOFF_REASONING=true` | triage (see below) | `REASONED_<x>` / `TRIAGE_RESOLVED` / `TRIAGE_CLARIFY` | A request is evidence, not an automatic trigger. |
| 3 | **Soft** mention with nothing else to answer ("talk to human", "can I talk to a human?") | CLARIFY | `HUMAN_MENTION_CLARIFY` | One short reply: asks what it is about, offers "connect me". Next mention = firm. |
| 4 | Model/provider failed | CLARIFY once, then ESCALATE | `TEMP_FAILURE` → `TECH_FAILURE` | Client retries are bounded (`LLM_MAX_RETRIES`, `LLM_TIMEOUT`). 2 consecutive failures escalate. |
| 5 | Greeting / thanks | RESOLVE | `SMALLTALK` | Deterministic regex, not model-claimed. |
| 6 | No authoritative document within `RAG_MAX_DISTANCE` | CLARIFY (never answers) | `NO_KNOWLEDGE` | Unresolved counter +1. 2nd: offers a human. 3rd (`UNRESOLVED_ESCALATE_AFTER`): ESCALATE `REPEATED_UNRESOLVED`. |
| 7 | Grounded but model unsure (`confidence < CONFIDENCE_MIN`) or model asks a question | CLARIFY | `LOW_CONFIDENCE` | Same unresolved ladder. |
| 8 | Grounded and confident | RESOLVE | `ANSWERED` | Resets counters. A soft human mention appends the offer. A model-suggested ESCALATE is **not** honoured (logged as `overridden`). |

Sentiment scores are **not** used. Frustration only matters through repeated unresolved turns, failures, or an explicit request.

## Reasoning protocol (`app/handoff/reasoning.py`) for a first firm request
1. **Find the underlying issue**: the message itself, else the last substantive customer message. If there is none, ask one question ("what is it about? or reply *connect me*"). The next request is persistent and is honoured.
2. **Check answerability**: retrieve authoritative documents and generate the answer to the underlying issue (same grounded pipeline as normal turns).
3. **Assess**: a separate model call returns `underlying_issue`, `reasons`, `bot_can_resolve`, `summary`. It is advisory.
4. **Validate** against backend facts: `NO_KNOWLEDGE` counts only if retrieval found nothing; `bot_can_resolve` counts only if the answer is grounded *and* confident; invented reasons are dropped; distress can never escalate alone.
5. **Score** with a fixed rubric (every term is logged in `decision_log.rubric`):

| Evidence | Points |
|---|---|
| Firm request | +3 |
| Each unresolved earlier turn (cap 3) | +1.5 |
| Each earlier system failure (cap 4) | +2 |
| No authoritative answer found | +2 |
| Validated need for account access / authorisation / judgement | +3 |
| Distress signal | +1 |
| Bot can resolve (grounded, confident) | −2 |

`total >= ESCALATE_SCORE` (default 5) ⇒ escalate (`REASONED_<primary reason>`, HIGH priority for account-access/authorisation), with a PII-masked case summary for staff.
Below 5 ⇒ answer the underlying issue and offer a person (`TRIAGE_RESOLVED`), or ask one clarifying question. Any failure of the reasoning step (model down, unparseable output) ⇒ the request is **honoured**, never trapped.
Floors that never enter triage: sensitive categories, persistent requests (2a). Set `HANDOFF_REASONING=false` to honour every firm request immediately.
Trade-off to be aware of: a first-time "I want a human" can now cost the customer one extra bot turn; they can always say "connect me" to bypass it.

### Example: "Talk to a human. What is your refund policy?"
Soft + substantive question → answered from the documents, then: *If you'd still like to speak with a person, just reply "connect me".*
`offer_pending=true`; replying "yes"/"connect me" (or asking again) becomes a firm request.

## Never claim what did not happen
`_escalate` moves `BOT/CLARIFY → HANDOFF_REQUESTED`, calls the queue, and only if it reports `ok` moves to `HUMAN_QUEUED`.
| Queue outcome | State | What the user is told |
|---|---|---|
| ok, staff inbox active in last 90 s | HUMAN_QUEUED | "I've passed this to our team (priority). A person will reply here…" |
| ok, nobody online | HUMAN_QUEUED | "I've logged your request… nobody is online… email founder@…" (true: it is durably queued) |
| queue failed / raised | HANDOFF_REQUESTED | "I couldn't reach our team… I can't confirm a transfer. Please email…" Next customer message retries. |
Staff replies are delivered **before** being recorded; a refused delivery (e.g. WhatsApp 24h window) returns 409 and records nothing.

## States (`conversations.handoff_state`)
`BOT_ACTIVE`, `CLARIFICATION_REQUIRED` (bot may reply) · `HANDOFF_REQUESTED`, `HUMAN_QUEUED`, `HUMAN_ACTIVE` (human owns it; **bot silent**, no hybrid mode) · `RESOLVED`, `CLOSED`.
Legal transitions are in `states.ALLOWED` and enforced by a guarded `UPDATE … WHERE handoff_state IN (…)` (`store.transition`), so concurrent
staff/bot/duplicate actions cannot both win. `store.apply_bot_turn` only writes while the bot still owns the chat; if staff took over while the
model was generating, the bot reply is discarded. A customer writing after RESOLVED/CLOSED reopens a fresh bot-handled case (counters reset).
Legacy `mode`/`needs_human`/`status` columns are derived from the state for older clients.

## Human-support integration (what exists / what does not)
Only the **built-in admin inbox** (`/widget/admin.html`) plus an optional Slack-compatible webhook (`HANDOFF_WEBHOOK_URL`, routing metadata only, no customer text).
Staff presence = recent inbox polling (`staff_presence`). There is **no** integration with a helpdesk, ticketing, phone/callback or on-call system.
To add one implement `HumanSupportQueue.enqueue(conv_ref, channel, priority, reason) -> EnqueueResult` and call `queue.set_queue(...)`; nothing else changes.

## Business decisions you should confirm
- The sensitive-category list and priorities (`app/handoff/signals.py`). Payout complaints escalate because the bot cannot look up accounts.
- `UNRESOLVED_OFFER_AFTER=2`, `UNRESOLVED_ESCALATE_AFTER=3`, `CONFIDENCE_MIN=0.4`, `ESCALATE_SCORE=5` and the rubric weights in `reasoning.py` (the weights are untuned judgement calls; review them against real conversations).
- Support hours / out-of-hours text (currently presence-based, no schedule).
