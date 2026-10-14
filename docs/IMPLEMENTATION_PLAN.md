# Implementation plan and status

## Done in this iteration (all in the existing codebase, no rewrite)
1. Stopped logging the Telegram token (httpx logger level).
2. Schema: idempotent migrations (`app/migrations.py`): handoff columns, `messages.external_id`; new `decision_log`, `staff_presence`.
3. Handoff: state machine, signals, pure policy, support-queue interface, honest user messaging, admin inbox state/priority/close.
4. RAG: asymmetric embeddings + re-embed tool, relevance threshold, source-trust split, grounded gate, structured model output, follow-up query, budgets, timeouts/retries.
5. Reliability: durable de-duplication, email at-least-once, bot reply discarded when staff take over.
6. Safety/ops: output filter, rate limits, metrics, decision log, readiness probe, erase + retention.
7. Reasoning protocol for first-time requests for a human (rubric, validated assessor, staff summary, logged score).
8. Tests (107) and `eval/retrieval_eval.py`.

## Before launch (highest value first)
| # | Item | Why |
|---|---|---|
| 1 | Rotate the Telegram bot token; check where server logs were stored | token was logged until now |
| 2 | Choose/measure a faster model or disable reasoning; set a latency budget | 8–28 s answers in smoke runs |
| 3 | Real human-support process: who is on the inbox, hours, out-of-hours text, backup contact | the only real queue is the inbox |
| 4 | HTTPS hosting; run one instance for pollers; set `CORS_ORIGINS`, `LOG_FORMAT=json`, `RETENTION_DAYS` | see architecture limits |
| 5 | Per-staff logins instead of one shared token | accountability |
| 6 | Grow `eval/dataset.jsonl` (real customer questions, Hindi/Hinglish), add an answer-faithfulness eval, re-calibrate `RAG_MAX_DISTANCE` after each re-ingest | 18 questions is a smoke test, not a benchmark |
| 7 | Error tracking (Sentry) + alert on poller failures, `handoff_failed_total`, queue age | silent failure modes |
| 8 | Privacy review: notice to users, vendor data processing, retention period | not legal advice, needs a lawyer |
| 9 | Tune the triage rubric weights / `ESCALATE_SCORE` on real conversations (review `decision_log.rubric` weekly) | weights are initial judgement |
| 10 | Telegram/WhatsApp at-least-once processing (persist before ack) | currently a crash can drop one message |

## Deliberately not done
No migration to another orchestration framework (none needed). No reranker (eval does not justify it). No OpenTelemetry (a per-message trace id + metrics suffice for now).
No external helpdesk/callback integration (none exists; interface ready). No hybrid bot+human mode.
