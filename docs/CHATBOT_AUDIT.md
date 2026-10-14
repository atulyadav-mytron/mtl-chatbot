# Chatbot audit (2026-10-12)

Status legend: **IMPLEMENTED** (code exists and was exercised) · **PARTIAL** · **MISSING** · **UNVERIFIED** (code exists, not proven against the real thing).
"Tested" means automated tests that I ran (mocked model, real Postgres test DB); "smoke" means one manual run through the real model + dev database;
nothing here is production-verified.

## Traced message path (before changes)
Web `POST /api/chat` · Telegram `handle_update` · email `process_message` · WhatsApp `handle_message` → `service.handle_inbound` → store customer message →
if `mode=="human"` silent, else `run_agent` (LangGraph retrieve top-k → `respond`) → string scan for `[[HANDOFF]]` **or** `HANDOFF_RE` on the user text → reply.
**Handoff defect:** `HANDOFF_RE` matched any "human"/"representative"/"talk to someone" and flipped to human mode with no reasoning; the model could also hand off by emitting a token.
The reply claimed "I've notified our team" regardless of whether anyone was notified.

## 1. LLM and RAG
| Requirement | Status | Evidence |
|---|---|---|
| Ingestion + cleaning (website, docs, WhatsApp chats) | IMPLEMENTED | `app/ingestion/*`; parser tests; website dry-run + live ingest (276 chunks). PII masking: phone, email, contributor IDs (names are **not** masked). |
| Chunking | IMPLEMENTED (untuned) | heading-based (~1200 chars) / turn-based; sizes not optimised. |
| Embeddings | **DEFECT, fixed** | Queries and passages were embedded identically; NVIDIA retrieval models need `input_type` query/passage. Fixed in `app/llm.py` (`AsymmetricEmbeddings`); all 289 vectors re-embedded (`ingestion/reembed.py`, backup table `knowledge_base_backup_20261012`). |
| Vector store | IMPLEMENTED | pgvector `halfvec(2048)` + HNSW cosine; exercised live. |
| Retrieval relevance | **MISSING → IMPLEMENTED** | Was top-k always injected. Now `RAG_MAX_DISTANCE=0.78` from `eval/retrieval_eval.py`: answerable ≤0.754 (English), off-topic ≥0.824. Dataset is only 18 questions. |
| Metadata filtering / trust | PARTIAL | Source-trust split (authoritative vs examples). No per-tenant filter (single tenant). |
| Source-grounded answers | PARTIAL | Source URLs are in the prompt and in `Generation.sources`; the user-facing reply does not cite them and citation is not enforced. |
| Follow-up retrieval | MISSING → IMPLEMENTED | Short follow-ups are embedded with the previous user turn (`build_query`, tested). |
| Context window | PARTIAL | Character budgets (history, context), not exact tokens. |
| Missing knowledge / hallucination | PARTIAL | Hard gate: no authoritative chunk ⇒ model text discarded (tested + smoke: injection and off-topic got "no reliable information"). Smoke found an unsupported negative claim ("we don't pay in bitcoin") when a nearby chunk existed; prompt tightened, not re-verified. |
| Low-confidence handling | UNVERIFIED | Implemented and tested with mocks; the model's self-reported confidence is uncalibrated. |
| Retrieval evaluation | IMPLEMENTED | hit@5 = 13/13 on the small set. |
| Answer-quality evaluation | **MISSING** | No automated groundedness/faithfulness eval. |
| Reranking | Not added | hit@5 already 100% on the eval set; revisit if the knowledge base grows. |
| Cross-customer isolation | IMPLEMENTED | History keyed by conversation; tested (A's content never in B's prompt; erase affects only A). Past chats are only tone examples. |
| Provider failures | PARTIAL | `LLM_TIMEOUT`, `LLM_MAX_RETRIES`, embedding retries with backoff; failure → apology → escalate after 2 (tested with mocks). Real provider fault injection not done. |
| Latency | **RISK** | Smoke runs took 8–28 s per answer (Nemotron, up to ~2800 output tokens). Telegram's typing indicator lasts ~5 s. Consider a faster/non-reasoning model before launch. |
| Romanized Hindi | WEAKNESS | "mujhe paise kaise milenge" scores 0.861 (above threshold) ⇒ treated as unanswerable. |

## 2. Integrations and orchestration
| Requirement | Status | Evidence |
|---|---|---|
| Shared business logic | IMPLEMENTED | all four channels call `handle_inbound`; tested identical policy across channels. |
| Conversation ids / identity / history | IMPLEMENTED | `<channel>:<id>`, hashed for email/WhatsApp. Cross-channel identity linking: MISSING (by design). |
| Tool calling / API authorization | N/A | The model has no tools. Documented. |
| Structured validation | IMPLEMENTED | Pydantic request models; `LLMOutput` validation (tested). |
| Duplicate handling | **PARTIAL → IMPLEMENTED** | Was in-memory only. Now durable unique `external_id` (tested). Double-clicked staff replies are not de-duplicated. |
| Retries / recovery | PARTIAL | Email: at-least-once (marks read after processing, 3 attempts). Telegram: offset advances before processing, so a crash mid-handling can lose that message. WhatsApp: acknowledged before processing; Meta will not retry. |
| Consistent handoff | **DEFECT → IMPLEMENTED** | See `HUMAN_HANDOFF_POLICY.md`. |
| Reasoned escalation (triage rubric for a first request) | IMPLEMENTED (unit + integration tested with a mocked assessor; one live-model smoke run) | `app/handoff/reasoning.py`; rubric weights are untuned judgement calls. |
| No bot/human collisions | IMPLEMENTED (small residual) | CAS state + `apply_bot_turn`; tested. A reply can still cross a staff reply in the instant between the DB write and the channel send. |
| Multi-process safety | PARTIAL | State is DB-guarded; locks, limiters, metrics are in-process; pollers must be single-instance. |

## 3. Operations
| Requirement | Status |
|---|---|
| Structured logs | IMPLEMENTED (`LOG_FORMAT=json`, trace id) |
| End-to-end tracing | PARTIAL (per-message trace id only; no OpenTelemetry) |
| Error tracking | MISSING (recommend Sentry) |
| Latency / tokens | IMPLEMENTED (metrics + `decision_log`). Cost in currency: MISSING |
| Handoff / resolution metrics | IMPLEMENTED (`/metrics`, `/admin/api/metrics/summary`) |
| Regression tests | IMPLEMENTED (107 passing) |
| Health checks | IMPLEMENTED (`/health`, `/health/ready`); alerting/monitoring: MISSING |

## 4. Safety and security
| Requirement | Status | Notes |
|---|---|---|
| **Secret leakage in logs** | **DEFECT, fixed** | `logging.basicConfig(INFO)` made httpx log the Telegram bot token on every poll (reproduced). httpx/httpcore now WARNING. **Rotate the Telegram bot token** if those logs were stored. |
| Prompt injection (direct/indirect) | PARTIAL | Delimiters + tag neutralisation, system rules, no tools, output filter, detection metric. Mock tests + 1 smoke case; no real red-team. |
| Output safety | IMPLEMENTED | secret redaction, prompt-leak block, phone/email masking (company domain allowed). A test caught and fixed a bug that masked the support address. |
| Admin auth | PARTIAL | Single shared token, constant-time compare, failed-attempt limiter. No per-user accounts/audit. |
| Webhook auth | IMPLEMENTED (unit-tested) | WhatsApp HMAC signature, Telegram secret header. Not verified against live Meta/Telegram. |
| Rate limiting | IMPLEMENTED | per conversation, per web IP, admin failures (in-process). |
| PII | PARTIAL | regex masking only; names and free-text identifiers can remain. |
| Retention / deletion | IMPLEMENTED (opt-in) | erase endpoint + retention job; backups and vendor retention out of scope. |
| Compliance (GDPR/DPDP) | NOT CLAIMED | Needs legal review, notices and a data-processing review of NVIDIA/Meta/Google. |
