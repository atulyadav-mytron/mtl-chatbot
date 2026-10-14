# Deploying the chatbot on the VM (annotation-portal-ui)

Port 8010 (bot) and 5433 (database, localhost only) are used so nothing existing on the VM is touched.

1. **Check the VM:** `docker --version; docker compose version; df -h /; free -h; ls ~/.local/bin/uv`
   Install Docker / uv only if missing (`curl -LsSf https://astral.sh/uv/install.sh | sh`).
2. **Get the code:** `git clone https://github.com/atulyadav-mytron/mtl-chatbot.git ~/mtl-chatbot` (private repo: needs a token or deploy key).
3. **Database:** `cd ~/mtl-chatbot && export POSTGRES_PASSWORD=$(openssl rand -hex 16) && echo $POSTGRES_PASSWORD`
   (save it), then `docker compose -f deploy/docker-compose.prod.yml up -d`.
4. **Config:** `cp deploy/env.production.example .env`, fill it in (same password in DATABASE_URL), `chmod 600 .env`.
5. **Dependencies:** `uv sync --python 3.12`.
6. **Knowledge:** `uv run python -m app.ingestion.website https://www.mytronlabs.com` then `uv run python -m app.ingestion.documents data/knowledge/`.
7. **Service:** copy `deploy/mtl-chatbot.service` to `/etc/systemd/system/`, `sudo systemctl daemon-reload && sudo systemctl enable --now mtl-chatbot`.
   Check: `curl localhost:8010/health/ready`.
8. **nginx + HTTPS** (after the DNS record exists): see the header of `deploy/nginx-chat.mytronlabs.com.conf`.
9. **Test:** `curl https://chat.mytronlabs.com/health/ready` and `curl -I https://chat.mytronlabs.com/widget/widget.js`.
10. **Go live:** set `NEXT_PUBLIC_CHATBOT_URL=https://chat.mytronlabs.com` in the website's `.env` on the VM, rebuild, restart `mtl-frontend`.

Rollback: remove that line, rebuild, restart. Logs: `journalctl -u mtl-chatbot -f`.
