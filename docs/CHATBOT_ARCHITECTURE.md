# Architecture

```
 Web widget ─┐                     ┌────────────── app/service.py: handle_inbound ──────────────┐
 Telegram ───┤  channel adapters   │ dedupe(external_id) → rate limit → per-conversation lock    │
 Email ──────┤  (verify, parse,    │ → state check ──(human owns? stay silent)                   │
 WhatsApp ───┘   deliver)  ──────► │ → signals → [agent/graph.py: retrieve → generate]           │
                                   │ → handoff/policy.decide → execute (queue / state) → sanitise │
 Admin inbox ◄──► app/api/admin.py └─────────────── persist (messages, decision_log) ────────────┘
                                          Postgres + pgvector (single store)
```
**Rule:** channels contain delivery logic only. All behaviour (memory, RAG, policy, handoff) is in `app/service.py` and below.

## Components
| Area | Files |
|---|---|
| Channels | `app/channels/{telegram,email,whatsapp}.py`, web in `app/api/main.py` |
| Orchestration | `app/service.py` |
| Generation (LangGraph, 2 nodes, stateless) | `app/agent/graph.py`, `app/llm.py` |
| Handoff | `app/handoff/{states,signals,policy,reasoning,queue,store}.py` |
| Safety / ops | `app/safety.py`, `app/ratelimit.py`, `app/observability.py` |
| Data | `app/db.py`, `app/migrations.py`, `app/conversations.py` |
| Ingestion | `app/ingestion/{website,documents,ingest,reembed}.py` |
| Evaluation | `eval/retrieval_eval.py`, `eval/dataset.jsonl` |

## Key decisions
- **Memory = `messages` table only.** Previously LangGraph's checkpointer duplicated it and diverged whenever the backend changed the reply. History is rebuilt per turn (char-budgeted). LangGraph is kept for retrieve→generate; no framework migration.
- **Embeddings are asymmetric** (`EMBEDDING_ASYMMETRIC=true`): queries `input_type=query`, documents `passage`. After changing model/mode run `python -m app.ingestion.reembed --apply`.
- **Source trust:** `website` + `document` are authoritative facts. `whatsapp_history` + `human_handoff` are tone examples only (capped, never quoted).
- **Grounding gate:** no authoritative chunk within `RAG_MAX_DISTANCE` (0.78, calibrated) ⇒ the bot may only ask a question; model text is discarded.
- **Model output is structured** (`LLMOutput` JSON, validated; unparseable output is treated as a neutral-confidence answer and counted in `llm_parse_failed_total`).
- **The model has no tools.** It cannot read accounts, change data, or authorise anything; there is no tool authorisation surface.
- **Idempotency:** `messages(conversation_id, external_id)` unique index (Telegram `tg:<update_id>`, WhatsApp `wa:<wamid>`, email `em:<Message-ID>`, web optional `client_msg_id`). Email is marked read only after processing (at-least-once + dedupe).
- **Conversation identity:** `<channel>:<id>`; email/WhatsApp ids are hashes (addresses/numbers live only in `channel_contacts`). The same person on two channels is two conversations (no identity linking).

## Scaling limits (single process assumed)
In-process: per-conversation `asyncio.Lock`, rate limiters, metrics, webhook/poller tasks. State changes are DB-guarded and safe across processes, but
run **exactly one** instance with the Telegram poller and email poller enabled (or use Telegram webhook mode + a leader for email), and put a proxy/Redis
rate limiter in front if you scale out. Metrics reset on restart (scrape `/metrics` into Prometheus or similar for history; `decision_log` persists).

## Observability
`LOG_FORMAT=json` for structured logs with a per-message `trace` id; httpx/httpcore forced to WARNING (Telegram's bot token is in request URLs).
`GET /metrics` (admin token): messages, decisions by reason, handoffs queued/failed, LLM latency/tokens/errors, retrieval ungrounded, overrides, duplicates, rate limits, filtered outputs.
`GET /admin/api/metrics/summary`: decision mix, grounded rate, override rate, latency, tokens, conversations by state (from `decision_log`).
`GET /health` liveness · `GET /health/ready` DB + configured channels. No distributed tracing/OpenTelemetry (not justified yet) and no error tracker (recommend Sentry).

## Data lifecycle
`DELETE /admin/api/conversations/{id}` erases messages, contact record and knowledge chunks learned from that chat. `RETENTION_DAYS>0` deletes RESOLVED/CLOSED
conversations idle that long (daily job; default off). Not covered: database backups, provider-side retention (LLM/embedding vendors), email server copies.

## Conversation history (web widget and admin inbox share it)
One persisted history per conversation: the `messages` table. `sender` = customer | ai | human | system; `visibility` = public | internal (internal never leaves staff tools).
Order is `messages.seq`, a per-conversation counter allocated by bumping `conversations.last_seq` inside the insert transaction, so the row lock makes sequence order equal commit order
(a global id cannot guarantee that, and a cursor on it can skip a late-committing message).
`GET /api/chat/{session_id}/messages?after_seq=|before_seq=&limit=` is the ONLY history read used by the widget: no cursor = latest page, `before_seq` = older page, `after_seq` = newer (polling and reconnect recovery).
Customer-facing shape: `id, seq, conversation_id, sender_type (user|assistant|human_agent|system), sender_id (null), sender_name (staff display name only), content, created_at, status, metadata{client_msg_id}`.
`POST /api/chat` still returns `reply/reply_id/mode/session_id` and now also `user_message_id` and `messages` (what the turn persisted). `GET .../updates` is deprecated (human replies only) and kept for cached older widgets.
The widget merges by message id and never replaces the conversation with a partial response; optimistic bubbles are reconciled through `client_msg_id`; cursors only advance from history pages.
Access control: the session id is an unguessable capability (the widget is anonymous, there are no user accounts); admin endpoints need the admin token. The same conversation on a second device requires an identity the widget does not have (see limitations).

## Verified-email history (web widget, 7 days)
Flow: widget -> `POST /api/identity/start {email}` (code mailed from the support mailbox) -> `POST /api/identity/verify {email, code, session_id}` -> the chat is linked to the verified address (`conversations.identity_id`).
A later visit keeps the same session; another device re-verifies and is switched to the saved conversation (its own anonymous chat is merged in, an open handoff survives the merge).
A typed email is never trusted. Codes: 6 digits, HMAC-stored, 10 min, 5 guesses, 3 per address per hour, 10 requests per IP per hour; answers never reveal whether an address is known.
A browser whose chat already belongs to a *different* verified person is never merged into the new identity.
"Registered" is enforced only through the `identity.is_registered(email)` hook (default: any address that proves ownership) because this service cannot see the website's user database.
Retention (`IDENTITY_RETENTION_DAYS`, 7): messages older than the window are invisible immediately (customer history, staff inbox, AI context), and `identity.purge_expired` deletes them (at startup, then every `IDENTITY_PURGE_INTERVAL` seconds), together with emptied conversations, identities with no activity, and any knowledge chunk learned from such a chat. "Approve for learning" is refused for these chats. Users can erase everything now with `POST /api/identity/delete` ("Delete history" in the widget).
Anonymous chats keep the previous behaviour (no 7-day rule). Not covered: database backups and mail-server copies of the code emails.
