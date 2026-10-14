# Mytron Labs Omnichannel Agent

Web widget, Telegram, email and WhatsApp share one engine (`app/service.py`). See `docs/`:
`CHATBOT_AUDIT.md` (what exists / what is missing), `CHATBOT_ARCHITECTURE.md`, `HUMAN_HANDOFF_POLICY.md`, `IMPLEMENTATION_PLAN.md`, `WHATSAPP_SETUP.md`.

```bash
cp .env.example .env && docker compose up -d db && uv sync --python 3.12
uv run uvicorn app.api.main:app --reload            # migrations run automatically on start
uv run python -m app.ingestion.website https://www.mytronlabs.com
uv run python -m app.ingestion.documents data/knowledge/
uv run python -m app.ingestion.reembed --apply       # after changing embedding settings
uv run python -m eval.retrieval_eval                 # retrieval quality + threshold calibration
uv run pytest                                        # integration tests need the Postgres container (DB `mytron_test` is created automatically)
```

## Website widget (`widget/widget.js`)
```html
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">  <!-- host page: needed for phones and iOS safe areas -->
<script src="https://YOUR_HOST/widget/widget.js" data-api="https://YOUR_HOST"></script>
```
- Views: floating bubble → panel → **expanded** (desktop/tablet) → **full screen** (CSS-based, all devices). On phones the header shows the full-screen control and, in full screen, a back arrow; the phone's Back gesture also returns to the floating widget.
- `data-history="off"` disables the History API integration (use it if the host site's router reacts badly to an extra history entry).
- **Saved history:** a visitor can verify their email with a one-time code to keep their chat for 7 days and see it again (also on another device). Needs the email settings and `IDENTITY_SECRET` or `ADMIN_TOKEN`.
- Runs in a Shadow DOM: host CSS cannot restyle it. `window.MytronChat.open() / .close() / .fullscreen()` are available to host pages.
