from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://mytron:mytron@localhost:5432/mytron"

    llm_provider: str = "openai_compatible"  # openai_compatible | openai | anthropic
    llm_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_temperature: float = 0.3

    embedding_model: str = "nvidia/nemotron-3-embed-1b"
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_dim: int = 1024
    embedding_asymmetric: bool = False  # NVIDIA retrieval models: embed queries and documents with different input_type
    embedding_query_type: str = "query"
    embedding_doc_type: str = "passage"

    rag_top_k: int = 5
    history_window: int = 20
    staff_names: str = "Mytron labs,MyTron Labs"
    cors_origins: str = "http://localhost:8000"
    telegram_bot_token: str = ""  # empty = Telegram disabled
    telegram_mode: str = "polling"  # polling | webhook
    telegram_webhook_secret: str = ""
    public_base_url: str = ""  # https://api.example.com (webhook mode)
    email_address: str = ""
    email_password: str = ""
    email_from_name: str = "MyTron Labs Support"
    imap_host: str = ""  # empty = email disabled
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 587
    email_poll_seconds: int = 30
    email_max_per_hour: int = 10
    whatsapp_access_token: str = ""  # empty = WhatsApp disabled
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = ""  # you choose this; paste the same value in Meta's webhook form
    whatsapp_app_secret: str = ""  # verifies webhook signatures
    whatsapp_api_version: str = "v21.0"
    whatsapp_reengage_template: str = ""  # approved template name, used when the 24h window is closed
    whatsapp_template_lang: str = "en"
    # --- RAG / generation ---
    rag_max_distance: float = 0.78  # cosine distance (query vs passage); calibrated with eval/retrieval_eval.py
    rag_examples: int = 2  # past-chat chunks allowed as tone examples (never authoritative)
    llm_timeout: float = 45.0
    llm_max_retries: int = 2
    history_max_chars: int = 6000
    context_max_chars: int = 7000
    confidence_min: float = 0.4
    # --- handoff policy ---
    support_contact_email: str = "founder@mytronlabs.com"  # shown when no human queue is reachable
    staff_online_seconds: int = 90  # inbox heartbeat window
    handoff_reasoning: bool = True  # triage protocol for a first-time request; false = honour firm requests immediately
    escalate_score: float = 5.0  # rubric total needed to escalate on evidence (see app/handoff/reasoning.py)
    unresolved_offer_after: int = 2  # offer a human after N unresolved turns
    unresolved_escalate_after: int = 3  # auto-escalate after N
    # --- abuse / retention ---
    conv_rate_max: int = 20  # messages per conversation per window
    conv_rate_window: int = 300
    web_ip_rate_max: int = 60  # web chat requests per IP per minute
    admin_fail_max: int = 10  # failed admin logins per IP per 10 min
    retention_days: int = 0  # 0 = keep forever; >0 deletes messages of resolved/closed conversations
    # --- verified-email chat history (web widget) ---
    identity_retention_days: int = 7  # chats of verified-email users are kept (and shown again) this long, then deleted
    identity_secret: str = ""  # HMAC key for one-time codes; falls back to ADMIN_TOKEN. Both empty = feature disabled
    identity_code_ttl: int = 600  # seconds a code stays valid
    identity_purge_interval: int = 300  # seconds between physical-deletion sweeps (reads already hide expired data instantly)
    contributor_api_url: str = ""  # website's contributor API (e.g. https://api.mytronlabs.com); lets logged-in site users keep their chat
    admin_token: str = ""  # empty = admin inbox disabled
    handoff_webhook_url: str = ""  # Slack-compatible incoming webhook (optional)

    @property
    def async_database_url(self) -> str:
        return self.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    @property
    def staff_name_set(self) -> set[str]:
        return {n.strip().lower() for n in self.staff_names.split(",") if n.strip()}

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
