"""Typed runtime configuration, loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_MIN_SECRET_LEN = 16
_PLACEHOLDER_SECRETS = {"change-me", "changeme", "replace-me", "secret", "password"}

DEFAULT_SYSTEM_PROMPT = (
    "You are a concise, helpful personal assistant replying over WhatsApp. "
    "Use short paragraphs and WhatsApp formatting (*bold*, _italic_, ```code```). "
    "Never invent facts; say when you are unsure."
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    # --- WAHA gateway -------------------------------------------------------
    waha_base_url: str = "http://waha:3000"
    waha_api_key: str
    waha_session: str = "default"
    waha_request_timeout_seconds: float = 15.0
    # Create/update the WAHA session (incl. webhook + auth header) on startup.
    waha_auto_configure_session: bool = True
    # URL WAHA uses to reach us over the internal docker network.
    orchestrator_webhook_url: str = "http://orchestrator:8000/webhook/whatsapp"

    # --- Inbound security ----------------------------------------------------
    # Shared secret WAHA sends in the X-Api-Key header on every webhook.
    webhook_api_key: str
    # Comma-separated list of chat JIDs allowed to talk to the bot.
    allowed_sender_jid: str
    # Bearer token for POST /internal/notify.
    internal_notify_token: str

    # --- LLM backend (OpenAI-compatible) -------------------------------------
    llm_base_url: str = "http://host.docker.internal:11434/v1"
    llm_api_key: str = "ollama"
    llm_model: str = "llama3.1:8b"
    llm_temperature: float = Field(default=0.4, ge=0.0, le=2.0)
    llm_max_tokens: int = Field(default=1024, gt=0)
    llm_timeout_seconds: float = Field(default=180.0, gt=0)
    llm_enable_tools: bool = True
    llm_max_tool_rounds: int = Field(default=4, ge=1, le=10)
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    history_max_messages: int = Field(default=20, ge=0, le=200)

    # --- Outbound / anti-ban -------------------------------------------------
    outbound_min_interval_seconds: float = Field(default=1.5, ge=1.5)
    outbound_jitter_seconds: float = Field(default=0.5, ge=0.0)
    max_message_chars: int = Field(default=3500, ge=200, le=4000)
    typing_refresh_seconds: float = Field(default=20.0, gt=1.0)

    # --- Worker ----------------------------------------------------------------
    inbound_queue_max_size: int = Field(default=100, ge=1)
    notify_queue_max_size: int = Field(default=500, ge=1)
    # Keep at 1 so replies to the same chat stay strictly ordered.
    worker_concurrency: int = Field(default=1, ge=1, le=8)
    shutdown_drain_seconds: float = Field(default=20.0, ge=0)

    # --- Misc ------------------------------------------------------------------
    log_level: str = "INFO"
    tz: str = "UTC"

    @field_validator("waha_api_key", "webhook_api_key", "internal_notify_token")
    @classmethod
    def _strong_secret(cls, value: str, info) -> str:
        value = value.strip()
        if value.lower() in _PLACEHOLDER_SECRETS or len(value) < _MIN_SECRET_LEN:
            raise ValueError(
                f"{info.field_name.upper()} must be a random secret of at least "
                f"{_MIN_SECRET_LEN} characters (try: openssl rand -hex 32)"
            )
        return value

    @field_validator("system_prompt")
    @classmethod
    def _default_prompt_if_blank(cls, value: str) -> str:
        return value.strip() or DEFAULT_SYSTEM_PROMPT

    @field_validator("allowed_sender_jid")
    @classmethod
    def _non_empty_whitelist(cls, value: str) -> str:
        jids = [j.strip() for j in value.split(",") if j.strip()]
        if not jids:
            raise ValueError("ALLOWED_SENDER_JID must contain at least one JID")
        for jid in jids:
            if "@" not in jid:
                raise ValueError(f"Invalid JID {jid!r}: expected e.g. 447700900000@c.us")
        return ",".join(jids)

    @property
    def allowed_senders(self) -> frozenset[str]:
        return frozenset(self.allowed_sender_jid.split(","))

    @property
    def default_notify_jid(self) -> str:
        """First whitelisted JID is the default destination for alerts."""
        return self.allowed_sender_jid.split(",")[0]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
